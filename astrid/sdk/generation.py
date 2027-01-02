"""Generation SDK helpers.

This module stays lightweight so ``import astrid.sdk`` exposes ``generate``
without loading model catalogs or generation backend registries until a
generation method is actually invoked.
"""

from __future__ import annotations

import builtins
import importlib
import json
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from functools import partial, wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Protocol

from astrid.sdk.command_timing import set_stage_detail, stage, timed_call

from ._module import _sdk_module
from .exceptions import (
    AstridSDKError,
    CapabilityInvocationError,
    CapabilityPreconditionError,
    CapabilityValidationError,
)
from .results import _reconstruct_generation_result

if TYPE_CHECKING:
    from astrid.core.generation.placement import Placement

    from .execution_request import ExecutionRequest
    from .results import InvocationResult


WorkflowFile = str | Path | Mapping[str, Any]

# Accepted for explicit use while its default-route qualification is pending.
_EXPLICIT_ONLY_ENTRIES = frozenset({"hunyuan-foley-local", "audio/hunyuan_video_foley"})
# Default entries are data: packs declare them (generation.defaults, entries[].default_for) and the
# user pins them in the generation settings document; see astrid.core.generation.defaults.

def _local_template(entry: Any, mode: str) -> str:
    return getattr(entry.modes[mode].backends.get("local"), "template", "")


class WorkflowInvocationClient(Protocol):
    def invoke_result(self, capability_id: str, *, kind: str, **kwargs: Any) -> InvocationResult: ...


_MISSING_INPUTS_PREFIX = 'missing required entry inputs: '
_PAID_EXECUTION_MARKER = 'requires approved paid execution'
#: The operator's own approval procedure; Astrid never approves a paid call for them.
_PAID_APPROVAL_DOC = 'astrid/packs/cloud_tools/docs/SKILL.md'
#: The modal machine's refusal name and message for a pin with no complete price card.
_PRICE_CARD_EXCEPTION = 'UnknownPriceError'
_PRICE_CARD_MESSAGE = 'no complete price card'
#: Boolean invocation flags whose repetition never changes meaning: a replayed
#: invocation keeps the caller's own occurrence and appends no second one.
_IDEMPOTENT_INVOCATION_FLAGS = ('--dry-run', '--json')


def _normalize_replay_paths(command: list[str]) -> list[str]:
    """Resolve an authored workflow path so a replay names one canonical file."""
    normalized = list(command)
    if normalized[:1] == ['workflow'] and len(normalized) > 1 and not normalized[1].startswith('-'):
        normalized[1] = str(Path(normalized[1]).resolve())
    return normalized


def _dedupe_replay_flags(argv: list[str]) -> list[str]:
    """Keep the first occurrence of each idempotent boolean flag the caller already wrote."""
    kept: list[str] = []
    for token in argv:
        if token in _IDEMPOTENT_INVOCATION_FLAGS and token in kept:
            continue
        kept.append(token)
    return kept


def _invocation_command(*extra: str) -> list[str] | None:
    """The caller's own command line, when this process ran one; never invented.

    The workflow path is resolved and each idempotent boolean flag is kept once,
    so a replayed invocation names one canonical file and carries
    ``--dry-run``/``--json`` exactly as often as the caller meant it to.
    """
    from astrid.core.generation.consent import current_consent_command

    command = current_consent_command()
    if not command:
        return None
    argv = _dedupe_replay_flags(_normalize_replay_paths(list(command)))
    for flag in extra:
        if flag in _IDEMPOTENT_INVOCATION_FLAGS and flag in argv:
            continue
        argv.append(flag)
    return ['astrid', 'generate', *argv]


def _missing_input_remediation(message: str) -> list[dict[str, Any]]:
    """A bare ``missing required entry inputs`` names the flag that fills each gap."""
    if not message.startswith(_MISSING_INPUTS_PREFIX):
        return []
    names = [name.strip() for name in message[len(_MISSING_INPUTS_PREFIX):].split(',') if name.strip()]
    if not names:
        return []
    flags = [item for name in names for item in ('--input', f'{name}=<{name}>')]
    command = _invocation_command(*flags)
    return [{'scope': 'read_only',
             'details': {'who': 'agent',
                         'action': ('Name every required input on the invocation, for example: '
                                    + ' '.join(f'--input {name}=<{name}>' for name in names)),
                         'inputs': names,
                         **({'then_argv': command} if command else {})}}]


def _paid_execution_remediation(message: str) -> list[dict[str, Any]]:
    """A paid run without an approval obtains a quote, then the operator approves it."""
    if _PAID_EXECUTION_MARKER not in message:
        return []
    quote = _invocation_command('--dry-run', '--json')
    return [{'scope': 'read_only',
             'details': {'who': 'human',
                         'action': ('Quote this exact call with --dry-run --json, then have the operator '
                                    f'approve it as {_PAID_APPROVAL_DOC} describes; Astrid never '
                                    'auto-approves a paid call.'),
                         'next_step': ' '.join(quote) if quote else 'astrid generate <same invocation> --dry-run --json',
                         'operator_doc': _PAID_APPROVAL_DOC,
                         **({'then_argv': quote} if quote else {})}}]


def _price_card_remediation(exc: BaseException) -> list[dict[str, Any]]:
    """An unpriced deployment pin is the operator's to record, never the agent's to guess."""
    if type(exc).__name__ != _PRICE_CARD_EXCEPTION and _PRICE_CARD_MESSAGE not in str(exc):
        return []
    return [{'scope': 'read_only',
             'details': {'who': 'human',
                         'action': ('Operator must pin the approved deployment image_id and price card with '
                                    '`astrid cloud_tools pin --profile <name>` and the approved build facts, '
                                    'then select the profile with ASTRID_MODAL_DEPLOYMENT_PROFILE=<name> '
                                    f'(see {_PAID_APPROVAL_DOC}) before quoting or running paid Modal calls.'),
                         'operator_doc': _PAID_APPROVAL_DOC,
                         'then_argv': ['astrid', 'cloud_tools', 'status', '--json']}}]


class GenerationInputError(CapabilityValidationError):
    """Keep the SDK validation taxonomy while carrying the shared envelope."""

    def __init__(self, message: str, *, entry=None, fixes=()):
        from astrid.core.generation.entries import public_description
        from astrid.core.generation.preflight import generation_error
        if entry is not None and 'inputs' in entry:
            entry = public_description(entry)
        remediations = [*fixes, *_missing_input_remediation(message),
                        *_paid_execution_remediation(message)]
        error = generation_error(ValueError(message), entry=entry, code='input_rejected',
                                 details={'constraint': message}, fixes=remediations)
        self.readiness = error.readiness
        self.code = 'input_rejected'
        self.fix = remediations[0]['details']['action'] if remediations else None
        super().__init__(message, details={'readiness': self.readiness})

    def to_envelope(self):
        return {**self.readiness, 'task_id': None}


def _declared_output_intent(workflow: Any, *, modality: str, metadata: Mapping[str, Any]) -> dict[str, Any]:
    """Admit one generation selector per declared final sink of a VibeComfy workflow.

    VibeComfy's runtime emits one managed output per declared sink, numbered in
    declaration order, and treats an output as a declared sink when it carries a
    node_id. The host binds each harvested output to the selector with its
    ordinal, so every declared sink must be admitted or the run is refused as an
    unauthorized output. Ordinal 0 stays the primary output; a later sink is
    published as its variant. Outputs the workflow did not declare still have no
    selector and are refused at host harvest. A workflow declaring no sink keeps
    the single legacy selector.
    """
    from .generation_publication import _stable_generation_intent

    outputs = getattr(workflow, "outputs", None) or ()
    declared = sum(1 for output in outputs if getattr(output, "node_id", None) is not None)
    intent = _stable_generation_intent(max(declared, 1), metadata=metadata, modality=modality)
    for selector in intent["groups"][0]["selectors"]:
        selector["required"] = True
    return intent


def _timed_generation_invocation(function, /, *args, **kwargs):
    with stage("invocation"):
        return function(*args, **kwargs)


def _import_generation_member(path: Path, controls: dict[str, Any], *,
                              approval_ref=None, expected_sha256=None) -> dict[str, Any]:
    with stage("object import"):
        import hashlib

        from astrid.core.execution.managed_inputs import managed_file_digest
        client = controls.get('client')
        importer = getattr(getattr(client, 'media', None), 'import_file', None)
        if not callable(importer):
            raise CapabilityPreconditionError(
                'generate with placement requires a connected Runtime client with '
                'media.import_file; use astrid generate or pass client= explicitly')
        invoke_out, invoke_project = _resolve_invoke_project(
            client=client, out=controls.get('out'), project=controls.get('project'),
            project_root=controls.get('project_root'))
        controls.update(out=invoke_out, project=invoke_project)
        data = path.read_bytes()
        sha256 = hashlib.sha256(data).hexdigest()
        if approval_ref is not None:
            from astrid.core.generation.placement import PaidCallApproval

            if sha256 != expected_sha256:
                raise GenerationInputError("paid execution input changed before transfer")
            try:
                PaidCallApproval.read(approval_ref)
            except ValueError as exc:
                raise GenerationInputError(str(exc)) from exc
        imported = importer(project=invoke_project, path=path)
        stored = getattr(imported, 'data', None) if getattr(imported, 'ok', False) else None
        if not isinstance(stored, Mapping):
            error = getattr(imported, 'error', None)
            raise CapabilityInvocationError(
                f'could not import generated {path.name}: '
                f"{getattr(error, 'message', None) or error or 'no result'}")
        try:
            actual = managed_file_digest(stored, path.name)
        except ValueError as exc:
            raise CapabilityInvocationError(str(exc)) from exc
        if actual != 'sha256:' + sha256:
            raise CapabilityInvocationError(f'imported generated {path.name} does not match its digest')
        return {'digest': actual, 'sha256': sha256, 'bytes': len(data), 'filename': path.name}


def _retain_generation_source(path: Path, controls: dict[str, Any]) -> dict[str, Any]:
    from tempfile import TemporaryDirectory
    data = path.read_bytes()
    with TemporaryDirectory(prefix="astrid-generation-source-") as scratch:
        snapshot = Path(scratch) / path.name
        snapshot.write_bytes(data)
        return _import_generation_member(snapshot, controls)


class _PendingMachineInputs:
    """Keep exact bytes local until the whole paid request can be checked."""

    def __init__(self, job_dirs):
        from tempfile import mkdtemp

        from astrid.core.generation.job_inputs import trusted_temp_path

        self.root = trusted_temp_path(Path(mkdtemp(prefix="astrid-machine-approval-")))
        self._paths = {}
        job_dirs.append(self.root)

    def stage(self, source: Path) -> dict[str, Any]:
        from shutil import copyfile
        from tempfile import mkdtemp

        from astrid.core.foundation.hash import sha256_file
        from astrid.core.generation.job_inputs import trusted_temp_path

        snapshot = trusted_temp_path(Path(mkdtemp(dir=self.root)) / source.name)
        copyfile(source, snapshot)
        digest = sha256_file(snapshot)
        self._paths[digest, source.name] = snapshot
        return {"sha256": digest, "digest": "sha256:" + digest,
                "filename": source.name, "bytes": snapshot.stat().st_size}

    def path(self, descriptor):
        return self._paths[descriptor["sha256"], descriptor["filename"]]

    def transfer(self, files, controls, admitted):
        from astrid.core.foundation.hash import sha256_file

        for descriptor in files.values():
            path = self.path(descriptor)
            if sha256_file(path) != descriptor["sha256"]:
                raise GenerationInputError("paid execution input changed before transfer")
        admitted.check_source()
        for descriptor in files.values():
            imported = _import_generation_member(self.path(descriptor), controls,
                                                approval_ref=admitted.approval_ref,
                                                expected_sha256=descriptor["sha256"])
            if imported != descriptor:
                raise GenerationInputError("paid execution input changed during transfer")


@contextmanager
def _snapshot_generation_workflow(path: Path):
    """Freeze a canonical bundle, including its declared source evidence."""
    from contextlib import ExitStack
    from tempfile import TemporaryDirectory

    class _TimedTemporaryDirectory:
        def __init__(self):
            self.directory = TemporaryDirectory(prefix='astrid-workflow-source-')

        def __enter__(self):
            return self.directory.__enter__()

        def __exit__(self, *exc):
            with stage("workflow snapshot cleanup"):
                return self.directory.__exit__(*exc)

    with ExitStack() as setup:
        setup.enter_context(stage("workflow snapshot"))
        original = path.expanduser().resolve()
        if original.is_dir():
            original = original / 'workflow.py'
        with _TimedTemporaryDirectory() as scratch:
            snapshot = Path(scratch) / original.name
            try:
                if original.suffix.lower() == '.py':
                    from vibecomfy.security.provenance import Provenance
                    from vibecomfy.workflow_bundle import _atomic_publish_pair, load_bundle

                    bundle = load_bundle(original, trust=Provenance.USER_CONFIRMED)
                    bundle.require_canonical_authority('snapshot generation workflow')
                    archive = original.with_name('source.json')
                    declared = None
                    if not archive.is_file():
                        metadata = bundle.workflow.metadata
                        declared = (metadata.get('source_workflow_path') or metadata.get('source_path')
                                    or metadata.get('source_workflow'))
                        if declared:
                            archive = Path(declared)
                            if not archive.is_absolute():
                                if archive.parts[0] == 'ready_templates':
                                    from vibecomfy.registry.ready import repo_ready_template_root
                                    archive = repo_ready_template_root().parent / archive
                                else:
                                    archive = original.parent / archive
                    # A declared member is required evidence, not an optional
                    # adjacent convenience file.
                    members = ({snapshot.with_name('source.json'): archive.read_bytes()}
                               if declared or archive.is_file() else {})
                    _atomic_publish_pair(snapshot, original.read_bytes(), bundle.ui_sidecar,
                                         expected=bundle, extra_members=members)
                else:
                    snapshot.write_bytes(original.read_bytes())
            except (OSError, ValueError) as exc:
                raise GenerationInputError(f'canonical workflow bundle could not be read: {original}: {exc}') from exc
            setup.close()
            yield snapshot


def _public_input_values(values):
    from astrid.core.generation.entries import merge_input_values
    values = dict(values)
    supplied = values.pop('inputs', {})
    try:
        return merge_input_values(values, supplied)
    except ValueError as exc:
        raise GenerationInputError(str(exc)) from exc


def _prompt_only_video(*, model, entry, inputs):
    """Identify an unselected video request containing only a prompt."""
    return model is None and entry is None and set(inputs) == {"prompt"}


_ALIGN_MODES = ('align', 'check', 'trust')


def _align_mode(align):
    if align not in _ALIGN_MODES:
        raise GenerationInputError(f"align must be one of {', '.join(_ALIGN_MODES)}")
    return align


_CLAIM_CONTROLS = frozenset({
    'max_usd', 'max_hourly_usd', 'deadline', 'offer_digest',
    'preparation_seconds', 'execution_seconds', 'idle_seconds',
    'capacity_timeout_seconds', 'wait_for_capacity', 'gpu', 'gpu_types', 'datacenter',
})


def _generation_controls(*, engine, consent):
    from astrid.core.generation.targets import canonical_engine
    if engine is not None:
        try:
            selected = canonical_engine(engine)
        except ValueError as exc:
            raise GenerationInputError(str(exc)) from exc
        # Plan 12 E1: an engine is valid when an admitted generation.engine implements it.
        from astrid.core.generation.entries import DuplicateEngineError, engine_table
        try:
            table = engine_table()
        except DuplicateEngineError as exc:
            raise GenerationInputError(str(exc)) from exc
        if not callable(getattr(table.get(selected), 'execute', None)):
            raise GenerationInputError(f'no admitted generation.engine contribution implements {selected!r}')
    from astrid.core.generation.consent import consent_scope
    if not isinstance(consent, (tuple, list)):
        raise GenerationInputError('consent must be a sequence of user_env or code=<token> choices; rent with `astrid machines claim`')
    try:
        for scope in consent:
            consent_scope(scope)
    except ValueError as exc:
        raise GenerationInputError(str(exc)) from exc
    return {name: value for name, value in
            (('engine', engine), ('consent', tuple(consent)))
            if value is not None and value != ()}
def _refuse_unbindable_engine(engine, *, site):
    """Refuse an engine override a ComfyUI-only path cannot bind (Plan 12 E1).

    ``launch``, ``describe`` and a workflow with no explicit target address the
    local or RunPod ComfyUI owner directly, so an admitted engine other than
    ``comfyui`` must fail here, before any work, rather than be silently dropped
    and run on ComfyUI. ``engine`` is already canonical and admitted by
    ``_generation_controls``.
    """
    if engine is None:
        return
    from astrid.core.generation.targets import canonical_engine
    selected = canonical_engine(engine)
    if selected != 'comfyui':
        raise GenerationInputError(
            f"{site} implements only 'comfyui'; the {selected!r} engine cannot be bound here")


def _runpod_preferences(client):
    """Read the effective RunPod policy without migration, using the caller's Runtime if available."""
    from astrid.core.generation import settings
    from astrid.packs.runpod.target_selection import read_runpod_preferences

    # Only a connection that serves app-state can hold the settings document.
    if hasattr(settings.transport_of(client), "get_user_app_state"):
        return read_runpod_preferences(client=client).as_mapping()
    return read_runpod_preferences().as_mapping()


def _runpod_job_preferences(preferences, datacenter):
    """Apply a per-job datacenter to a copied preference snapshot."""
    if datacenter is None:
        return preferences
    from astrid.packs.runpod.target_selection import PaidSelectionError, RunPodPreferences

    try:
        candidate = dict(preferences)
        selected = RunPodPreferences.from_mapping(candidate)
        datacenter = datacenter.strip() if isinstance(datacenter, str) else datacenter
        if (selected.volume_id is not None and selected.datacenter_id is not None
                and selected.datacenter_id != datacenter):
            raise GenerationInputError(
                f"--datacenter {datacenter!r} conflicts with the selected network volume's "
                f"datacenter {selected.datacenter_id!r}"
            )
        candidate["datacenter_id"] = datacenter
        return RunPodPreferences.from_mapping(candidate).as_mapping()
    except PaidSelectionError as exc:
        raise GenerationInputError(str(exc)) from exc


_NO_MACHINE = 'no machine: run `astrid machines claim`'
LOCAL_REFUSAL_SCOPE = ('refused locally before submission; nothing was sent to a machine; '
                       'any claimed machine is unaffected')


def _offline_invocation_preflight(workflow: Any, *, plan: Mapping[str, Any] | None,
                                  assets: Mapping[str, Any], comfy_url: str | None,
                                  lineage: Any, source_video: bool,
                                  approved_files: tuple[bytes, bytes] | None = None) -> None:
    """Run the same invocation preflight a live submission runs, offline, on the emitted bundle.

    Every dry run calls this so a request the live path would refuse is refused before a
    machine is required, claimed, or paid for. Refusals name their scope: they happened
    locally and nothing was sent anywhere.
    """
    from tempfile import TemporaryDirectory

    from vibecomfy.workflow_bundle import emit_bundle

    from astrid.core.generation.backends.comfy_target import managed_media_type
    from astrid.packs.vibecomfy.asset_manifest import build_asset_manifest, resolve_inputs
    from astrid.packs.vibecomfy.invocation_preflight import preflight_invocation

    # Mirror the live submission: run inputs come from the staged asset manifest, and a
    # workflow without managed assets compiles with none (its bindings are already sealed).
    sent = {name: value for name, value in (dict((plan or {}).get('bindings') or {})).items()
            if name not in assets}
    run_inputs: dict[str, Any] = {}
    source_path = None
    source_digest = None
    if assets:
        manifest = build_asset_manifest(assets, lineage=lineage)
        run_inputs = resolve_inputs(manifest, sent)
        record = next((row for row in manifest['assets'] if row.get('binding') == 'source_video'), None)
        if record is not None and source_video:
            source_path = assets['source_video']
            source_digest = 'sha256:' + str(record['sha256'])
    prompt = run_inputs.get('prompt')
    expected_prompt = prompt if isinstance(prompt, str) and prompt.strip() else None
    with TemporaryDirectory(prefix='astrid-dry-preflight-') as scratch:
        capsule = Path(scratch) / 'workflow.py'
        if approved_files is None:
            emit_bundle(workflow, capsule, {'operation': 'authored'})
        else:
            capsule.write_bytes(approved_files[0])
            capsule.with_suffix('.vibe.json').write_bytes(approved_files[1])
        try:
            for name, path in assets.items():
                if getattr(workflow.inputs.get(name), 'media_semantics', None) == 'audio':
                    managed_media_type(Path(path).expanduser(), 'audio')
            preflight_invocation(
                capsule, run_inputs=run_inputs, comfy_url=comfy_url or '',
                expected_prompt=expected_prompt, source_video_path=source_path,
                expected_source_digest=source_digest, phase='dry-run')
        except ValueError as exc:
            from astrid.core.generation.preflight import generation_error
            raise generation_error(ValueError(f'{exc}. {LOCAL_REFUSAL_SCOPE}.'),
                                   code='input_rejected') from exc


def _validate_workflow_build_inputs(entry: dict[str, Any], inputs: Mapping[str, Any]) -> dict[str, Any]:
    from astrid.core.generation.entries import validate_inputs

    values = dict(inputs)
    if values.get('count') == 1 and not any(
            'count' in (port['name'], *port.get('aliases', [])) for port in entry.get('inputs', [])):
        values.pop('count')  # single-output admission was checked by the target route
    return validate_inputs(entry, values)


@dataclass
class _WorkflowAdmissionState:
    documents: dict[tuple[str, str], Any] = field(default_factory=dict)
    entries: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)


def _admit_workflow_inputs(
    entry: str | Mapping[str, Any], inputs: Mapping[str, Any],
    controls: Mapping[str, Any], job_dirs: list[Path], state: _WorkflowAdmissionState,
) -> dict[str, Any]:
    """Apply a controller inspection hook and stage its project-owned dependencies."""
    from shutil import copyfile
    from tempfile import mkdtemp

    from astrid.core.contracts.errors import AstridError
    from astrid.core.generation.entries import (
        file_map_is_valid,
        find_entry,
        inspect_entry_inputs,
        read_file_map_document,
    )
    from astrid.core.generation.job_inputs import trusted_temp_path
    from astrid.sdk.media_handles import resolve_media_handle

    if isinstance(entry, str):
        entry = find_entry(entry)
    if entry is None or not entry.get("inspect_inputs_declared"):
        return {}

    values = dict(inputs)
    try:
        for port in entry.get("inputs", []):
            name = port["name"]
            if name not in values:
                continue
            kind = port["type"]
            key = (name, kind)
            if name == "request" and kind == "file":
                # The SDK's public request control is a document. Keep its file
                # format and inspect the same copy that the build will open.
                if key not in state.documents:
                    original = Path(values[name]).expanduser().resolve(strict=True)
                    directory = trusted_temp_path(Path(mkdtemp(prefix="astrid-generation-request-")))
                    job_dirs.append(directory)
                    state.documents[key] = str(copyfile(original, directory / original.name))
                values[name] = state.documents[key]
            elif kind == "file_map":
                if key not in state.documents:
                    supplied = read_file_map_document(values[name], allow_output_handles=True, allow_empty=True)
                    if not isinstance(supplied, Mapping) or supplied and not file_map_is_valid(
                            supplied, allow_output_handles=True):
                        raise CapabilityValidationError(f"{name} must be a readable map of asset IDs to files")
                    state.documents[key] = {
                        asset: str(Path(path).expanduser().absolute()) for asset, path in supplied.items()
                    }
                mapping = state.documents[key]
                if mapping and not file_map_is_valid(
                        mapping, allow_output_handles=port.get("allow_output_handle_keys") is True):
                    raise CapabilityValidationError(f"{name} must be a readable map of asset IDs to files")
                values[name] = dict(mapping)
        requirements = inspect_entry_inputs(entry, values)
    except (ValueError, OSError) as exc:
        if isinstance(exc, AstridError):
            raise
        raise CapabilityValidationError(str(exc)) from exc
    if requirements is None or not requirements.handle_ids:
        return {"inputs": values}

    client = controls.get("client")
    _, project = _resolve_invoke_project(client=client, out=controls.get("out"),
        project=controls.get("project"), project_root=controls.get("project_root"), dry_run=True)
    if client is None or not project:
        raise CapabilityValidationError("media handles require a project and Runtime connection")
    context = dict(controls.get("idempotency_context") or {})
    if "media_handles" in context:
        raise CapabilityValidationError("media_handles is reserved for resolved media lineage")
    port = requirements.file_map_port
    root = trusted_temp_path(Path(mkdtemp(prefix="astrid-media-handles-")))
    job_dirs.append(root)
    mapping = dict(values.get(port) or {})
    lineage = []
    for index, handle in enumerate(requirements.handle_ids):
        descriptor, record = resolve_media_handle(client, project, handle)
        lineage.append({"port": requirements.lineage_port, **record})
        opened = client.media.open(project, descriptor["digest"], materialize=True,
            cache_root=root / str(index), preview_bytes=0,
            max_bytes=max(descriptor["size_bytes"], 1))
        if not opened.ok:
            raise CapabilityValidationError(f"cannot open media handle {handle!r}: {opened.error.message}")
        mapping[handle] = opened.data["local_path"]
    context["media_handles"] = lineage
    return {"project": project, "inputs": {**values, port: mapping}, "idempotency_context": context}


def offline_request_preflight(entry_id: str, *, mode: str | None, inputs: Mapping[str, Any],
                              discovery: Any = None) -> None:
    """Refuse an explicit entry request locally, without a facade, Runtime or machine.

    Compiles the named shipped entry for these inputs and runs the invocation preflight a
    submission would run. Auto-selected requests have no single entry to compile.
    Entries with a controller inspection hook use the facade for build preflight.
    """
    from astrid.core.generation import entries as workflow_entries

    row = discovery.find_entry(entry_id) if discovery is not None else workflow_entries.find_entry(entry_id)
    if (row is None or row.get('action')
            or workflow_entries.inspect_entry_inputs(row, inputs) is not None):
        return
    chosen_mode = mode or (row.get('modes') or [None])[0]
    values = dict(inputs or {})
    workflow, plan, assets = timed_call("workflow build", workflow_entries.prepare,
        workflow_entries.bundle_path(row), target_client=None, mode=chosen_mode,
        binds=row.get('binds'), defaults=row.get('defaults'), values=values)
    _offline_invocation_preflight(workflow, plan=plan, assets=assets or {}, comfy_url=None,
                                  lineage=None, source_video=True)


def _explicit_workflow_needs(needs):
    """An explicit workflow does not need a named audio catalog slot.

    Keep all other review needs; the producer's stable code, not its wording,
    identifies this one advisory requirement.
    """
    return [need for need in needs if need.get('code') != 'audio_mode_unknown']


def _admit_generation_placement(selector, *, dry_run, client=None, project_root=None, extra_pack_roots=()):
    """Choose one destination before retaining user files or preparing a live job."""
    from astrid.core.generation import placement as placements

    # A saved default may select a machine but can never supply an approval.
    reference = None
    if isinstance(selector, Mapping) and "approval_ref" in selector:
        selector = dict(selector)
        reference = selector.pop("approval_ref")
        if not selector.get("kind") or not isinstance(reference, str):
            raise GenerationInputError("a paid approval requires an explicit machine kind and reference")
    resolved = placements.resolve_placement(placements.request_from_selector(selector),
                                            client=client, repo=project_root)
    admitted = placements.admit_placement(resolved, repo=project_root, extra_pack_roots=extra_pack_roots)
    if reference is not None and not admitted.identity.get("paid"):
        raise GenerationInputError("this machine does not accept a paid call approval")
    if not dry_run and admitted.identity.get("paid"):
        if not reference or admitted.identity["lifecycle"] != "per_call":
            raise GenerationInputError(f"{resolved.kind} requires approved paid execution before submission")
        excluded = [admitted.contribution.path.parents[2], *map(Path, extra_pack_roots)]
        if project_root is not None:
            excluded.append(Path(project_root))
        try:
            approval = placements.PaidCallApproval.read(reference, excluded_roots=excluded)
        except ValueError as exc:
            raise GenerationInputError(str(exc)) from exc
        if approval.provider_binding != admitted.provider_binding:
            raise GenerationInputError("paid approval differs from the admitted machine or pack pin")
        admitted = replace(admitted, approval_ref=reference)
    return admitted


def sealed_worker_pack_registry(admitted):
    """The pack registry a sealed single-call worker can admit, or ``None`` for any other target.

    A ``per_call`` machine runs exactly one operator-pinned image, so its Astrid pack inventory
    is the built-in tree that image baked. Preparation must admit contributions from that same
    inventory: the build commitment names every admitted provider, and a worker that never saw
    the host's personal collection, managed sources, project root or ``ASTRID_PACKS_PATH``
    roots cannot recompute a commitment that counted them — the paid call then dies inside the
    container on a commitment mismatch after attestation. A lease-backed (``retained``) or
    local target keeps the host's own inventory, which is what its machine really runs.
    """
    if admitted is None or admitted.contribution is None:
        return None
    identity = admitted.identity
    if not isinstance(identity, Mapping) or identity.get('lifecycle') != 'per_call':
        return None
    from astrid.core.extensions.registry import built_in_pack_registry

    return built_in_pack_registry()


def _machine_policy(admitted, *, engine, consent, preview=False):
    from astrid.packs.generation.extensions.points.machine_protocol import (
        DEFAULT_MAX_LIFETIME_S,
        MAX_LIFETIME_S,
    )

    placement = admitted.placement
    user_consent = [scope for scope in consent if scope == "user_env"]
    idle = placement.policy.requested_idle_timeout_s
    if admitted.runpod:
        return _runpod_placement_policy(engine=engine, machine=placement.machine,
                                        consent=user_consent, idle_timeout_s=idle)
    policy = {"kind": placement.kind, "engine": engine, **admitted.identity}
    if admitted.approval_ref is not None:
        policy["approval_ref"] = admitted.approval_ref
    if placement.machine is not None:
        policy["machine"] = placement.machine
    if user_consent:
        policy["consent"] = user_consent
    if placement.policy.gpu_types:
        policy["gpu_types"] = list(placement.policy.gpu_types)
    if idle is not None:
        policy["idle_timeout_s"] = idle
    if admitted.identity.get("lifecycle") == "per_call":
        # One authoritative bound on the call, inside the policy: the worker
        # digest and the request the host approves both cover it.
        policy[MAX_LIFETIME_S] = (placement.policy.requested_max_lifetime_s
                                 if placement.policy.requested_max_lifetime_s is not None
                                 else DEFAULT_MAX_LIFETIME_S)
    # A preview (dry-run readiness or a paid quote) runs the same admitted
    # local policy check as submission: check_policy only invokes the
    # machine's validate_policy on a copy, with no binding or transport, so
    # an invalid policy is refused here instead of quoted as validated.
    # The preview flag is retained for callers; it no longer skips the check.
    _ = preview
    try:
        admitted.check_policy(policy)
    except Exception as exc:  # noqa: BLE001 - a provider refusal must stop before invocation
        message = f"{placement.kind} refused the generation policy: {exc}"
        raise GenerationInputError(message, fixes=_price_card_remediation(exc)) from exc
    return policy


def _seed_pin_fix(seed: int, command: list[str] | tuple[str, ...]) -> dict[str, Any]:
    """The read-only replay of a quote whose seed was rolled rather than supplied.

    The quote already bound every caller-supplied input, so one more ``--input``
    pin is all a replay needs to reach the same ``request_sha256``.
    """
    return {"scope": "read_only",
            "details": {"action": (f"The quote resolved seed {seed} because none was supplied; "
                                   f"replay with --input seed={seed} to reproduce this exact "
                                   "request_sha256."),
                        "who": "agent", "seed": seed,
                        "then_argv": [*command, "--dry-run", "--input", f"seed={seed}"]}}


def _require_claimed_machine(kind, machine=None):
    """Read local custody only; the owning host rechecks it before running."""
    import time

    from astrid.core.generation.placement import _runpod_leases

    now = time.time()
    live = [row for row in _runpod_leases(kind)
            if row.get('live') and row.get('state', 'idle') in {'idle', 'active', 'preparing'}
            and (row.get('release_at') is None or row['release_at'] > now)]
    if machine is not None:
        live = [row for row in live if machine in {row.get('machine'), row.get('id')}]
    if not live:
        raise GenerationInputError(_NO_MACHINE)


def _runpod_placement_policy(*, engine, machine=None, consent=(), idle_timeout_s=None):
    """A job may shorten its warm hold; the claim owns its paid bounds."""
    return {'kind': 'runpod', 'engine': engine,
            **({'machine': machine} if machine else {}),
            **({'consent': list(consent)} if consent else {}),
            **({'idle_timeout_s': idle_timeout_s} if idle_timeout_s is not None else {})}


def _require_runpod_claim_host(client):
    """Refuse manual acquisition without a ready Runtime host registration."""
    from astrid.core.generation.settings import transport_of
    from astrid.sdk.capability_selection import select_capability_row
    from astrid.sdk.pagination import paged_rows

    transport = transport_of(client)
    reader = getattr(transport, "list_capabilities", None)
    rows = paged_rows(reader) if callable(reader) else None
    row = select_capability_row(rows or (), "runpod.claim")
    if row is None or row.get("status") != "ready":
        raise GenerationInputError("claim requires a running Astrid host; start Astrid and retry `astrid machines`")


def _runpod_operation(operation, *, client, wait, include_quote=False, preferences=None, machine_id=None,
                      consent=None, until_release=False, requested_idle_seconds=None, timeout_seconds=None, fresh_claim=False):
    """Submit an ordinary task to the retained host's target owner."""

    if operation == "claim" or fresh_claim:
        _require_runpod_claim_host(client)
    # Cleanup addresses retained custody, never mutable or unreadable settings.
    # Plain status leaves preferences unset so the retained owner wins; a
    # quote reads effective preferences without migrating the legacy document.
    selected = ({} if operation in {"ls", "release"} else
                None if operation == "status" and not include_quote and preferences is None else
                preferences if preferences is not None else _runpod_preferences(client))
    policy = {"kind": "runpod", "engine": "comfyui", "preferences": selected}
    if fresh_claim:
        if operation != "status":
            raise GenerationInputError("fresh claim disclosure requires status")
        policy["fresh_claim"] = True
    if machine_id is not None:
        if operation not in {"release", "keep"} or not isinstance(machine_id, str) or not machine_id.strip():
            raise GenerationInputError("exact machine operation requires a nonempty machine id")
        policy["machine"] = machine_id
    if operation in {"keep", "claim"}:
        from astrid.packs.runpod.target_selection import PaidRunConsent

        if operation == "keep" and (machine_id is None or type(until_release) is not bool):
            raise GenerationInputError("keep requires an exact machine and a boolean until-release selection")
        if isinstance(consent, PaidRunConsent):
            consent = asdict(consent)
        if not isinstance(consent, Mapping):
            raise GenerationInputError(f"{operation} requires fresh paid consent")
        policy["paid_consent"] = dict(consent)
        if operation == "keep":
            policy["until_release"] = until_release
        else:
            from astrid.packs.runpod.target_selection import _number
            policy["requested_idle_seconds"] = _number(requested_idle_seconds, "claim retention seconds")
    elif consent is not None or until_release:
        raise GenerationInputError("paid keep consent requires the keep operation")
    inputs = {"placement_policy": json.dumps(policy, sort_keys=True, separators=(',', ':'), allow_nan=False)}
    if operation == 'status':
        inputs['include_quote'] = include_quote
    sdk_module = importlib.import_module('astrid.sdk')
    invoke = client.invoke_result if client is not None else sdk_module.invoke_result
    return invoke('runpod.' + operation, kind='action', inputs=inputs, client=client,
                  wait=wait, read_managed_outputs=False, **(
                      {"timeout_seconds": timeout_seconds} if timeout_seconds is not None else {}))


def _runpod_status(*, client, include_quote, preferences=None, fresh_claim=False):
    result = _runpod_operation('status', client=client, wait=True, include_quote=include_quote,
                               preferences=preferences, fresh_claim=fresh_claim)
    if not result.ok:
        message = 'target status task failed'
        if fresh_claim:
            error = result.error
            message += ': ' + str(error.get('message', error) if isinstance(error, Mapping) else error)
        raise CapabilityInvocationError(message, details={'error': result.error})
    settled = result.raw_result.get('result', {})
    payload = settled.get('payload', settled) if isinstance(settled, Mapping) else {}
    status = payload.get('target_operation') if isinstance(payload, Mapping) else None
    if not isinstance(status, Mapping):
        raise CapabilityInvocationError('target status task omitted its owner evidence')
    return dict(status)


def _modality_controls(*, engine, consent, align) -> dict[str, Any]:
    """The controls image, video and audio build from their public keywords."""
    controls = _generation_controls(engine=engine, consent=consent)
    if align is not None:
        controls['align'] = _align_mode(align)
    return controls


def build_script_settlement_effect(
    capability: Any,
    *,
    project: str,
    spec: Any,
    variant_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The ``generation.publish_v1`` effect admission predeclares for this script run."""
    from astrid.core.generation.script import build_script_generation_intent
    from astrid.sdk.invocation import _generation_publish_effect

    return _generation_publish_effect(
        capability, project=project, generation_intent=build_script_generation_intent(spec),
        variant_context=variant_context)


def _generation_boundary(method):
    """Project legacy SDK failures without changing their exception taxonomy."""
    @wraps(method)
    def call(*args, **kwargs):
        from astrid.core.contracts.errors import AstridError
        from astrid.core.generation.preflight import generation_error
        from astrid.core.pack.discovery import pack_discovery_scope
        try:
            with pack_discovery_scope():
                result = method(*args, **kwargs)
        except AstridSDKError as exc:
            if not callable(getattr(exc, 'to_envelope', None)):
                canonical = generation_error(exc)
                exc.readiness = canonical.readiness
                exc.task_id = canonical.task_id
                exc.to_envelope = canonical.to_envelope
            raise
        except AstridError as exc:
            canonical = generation_error(exc)
            if canonical is exc:
                raise
            raise canonical from exc
        from .results import InvocationResult
        if isinstance(result, InvocationResult) and not result.ok and result.error is not None:
            from dataclasses import replace
            return replace(result, error=generation_error(result.error or {
                'code': 'generation_failed', 'message': 'Generation did not succeed.'},
                task_id=result.kernel_task_id).to_envelope())
        return result
    return call


def _load_model_registry(
    *,
    project_root: str | Path | None = None,
    extra_pack_roots: tuple[str, ...] = (),
) -> Any:
    """Lazily load the generation model registry."""
    from astrid.core.model_catalog.registry import ModelRegistry

    registry = timed_call("model registry", ModelRegistry.load_default,
        **_sdk_module()._registry_load_kwargs(
            project_root=project_root,
            extra_pack_roots=extra_pack_roots,
        ),
    )
    # Mark the command-owned default assembly so only that verified-equivalent
    # registry can be reused by target model resolution. Scoped registries keep
    # the backend's legacy independent load and its original failure semantics.
    registry._astrid_default_generation_registry = (
        project_root is None and not extra_pack_roots
    )
    return registry


def _backend_accepts_keyword(method: Any, keyword: str) -> bool:
    """Return whether a callable accepts a keyword without invoking it."""
    import inspect

    try:
        parameters = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return False
    parameter = parameters.get(keyword)
    if parameter is not None and parameter.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    ):
        return True
    return any(parameter.kind is inspect.Parameter.VAR_KEYWORD
               for parameter in parameters.values())


def _infer_image_mode(
    explicit_mode: str | None,
    inputs: dict[str, Any],
) -> str:
    """Infer the image generation mode."""
    if explicit_mode is not None:
        return explicit_mode

    if inputs.get("image_ref"):
        return "i2i"
    return "t2i"


def _prepare_codex_image_ref(
    image_ref: Any,
    *,
    client: Any | None,
    project: str | None,
    project_root: str | Path | None,
    dry_run: bool,
) -> tuple[Any, str | None]:
    """Import a caller-local image before sending it to an executor worker."""
    import hashlib

    from astrid.core.execution.managed_inputs import managed_file_digest

    try:
        managed_file_digest(image_ref, "image_ref")
    except ValueError as exc:
        invalid_ref = exc
    else:
        return image_ref, project

    # Dry runs are read-only and must expose the same input refusal that the
    # executor would return if given this caller-local path.
    if dry_run:
        raise GenerationInputError(str(invalid_ref)) from invalid_ref

    if not isinstance(image_ref, (str, Path)):
        raise GenerationInputError(str(invalid_ref)) from invalid_ref
    path = Path(image_ref).expanduser()
    if not path.is_file():
        raise GenerationInputError(str(invalid_ref)) from invalid_ref
    path = path.resolve()

    importer = getattr(getattr(client, "media", None), "import_file", None)
    if not callable(importer):
        raise CapabilityPreconditionError(
            "image_ref is a caller-local file; generation requires a connected Runtime "
            "client with media.import_file to import it into the project"
        )

    invoke_out, invoke_project = _resolve_invoke_project(
        client=client, out=None, project=project, project_root=project_root,
    )
    del invoke_out
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    sha256 = digest.hexdigest()
    idempotency_key = "generation-image-ref-" + sha256
    imported = importer(project=invoke_project, path=path, idempotency_key=idempotency_key)
    stored = getattr(imported, "data", None) if getattr(imported, "ok", False) else None
    if not isinstance(stored, Mapping):
        error = getattr(imported, "error", None)
        raise CapabilityInvocationError(
            f"could not import image_ref {path.name}: "
            f"{getattr(error, 'message', None) or error or 'no result'}"
        )
    try:
        object_digest = managed_file_digest(stored, "image_ref")
    except ValueError as exc:
        raise CapabilityInvocationError(str(exc)) from exc
    if object_digest != "sha256:" + sha256:
        raise CapabilityInvocationError(f"imported image_ref {path.name} does not match its digest")
    return dict(stored), invoke_project


_EXPLICIT_ONLY_IMAGE_MODES: frozenset[str] = frozenset(
    {"edit", "inpaint", "outpaint", "upscale"}
)


def _reject_claim_controls(inputs):
    if not isinstance(inputs, Mapping):
        return
    removed = sorted(_CLAIM_CONTROLS.intersection(inputs))
    if removed:
        raise GenerationInputError(
            f"generate no longer accepts {', '.join(removed)}; use `astrid machines claim`")


def _reject_retired_generation_inputs(inputs: dict[str, Any]) -> None:
    """Reject removed public spellings instead of silently forwarding them."""
    if "target" in inputs:
        raise TypeError("generate.* no longer accepts 'target'; use placement=")
    if "backend" in inputs:
        raise TypeError("generate.* no longer accepts 'backend'; use execution")


_AUDIO_TTS_PASSTHROUGH_INPUTS = frozenset(
    {"voice", "rate", "volume", "pitch", "provider"}
)


def _speech_inputs_from_audio_request(inputs: dict[str, Any]) -> dict[str, Any]:
    """Map typed ``audio(mode='tts')`` inputs to exact-text speech inputs.

    ``prompt`` is accepted as the audio facade's historical main-text alias;
    the speech action itself receives only ``text`` and speech settings.
    Model and execution are explicit facade arguments and are intentionally not
    forwarded because they select the music backend, not speech authority.
    """
    unsupported = sorted(
        set(inputs) - _AUDIO_TTS_PASSTHROUGH_INPUTS - {"text", "prompt"}
    )
    if unsupported:
        raise CapabilityValidationError(
            "generate.audio(mode='tts') accepts text, voice, rate, volume, pitch and provider; "
            f"unsupported input(s): {', '.join(unsupported)}"
        )
    text = inputs.get("text")
    prompt = inputs.get("prompt")
    if text is not None and prompt is not None and text != prompt:
        raise CapabilityValidationError(
            "mode='tts' received conflicting text and prompt; pass only text"
        )
    spoken = text if text is not None else prompt
    if not isinstance(spoken, str) or not spoken.strip():
        raise CapabilityValidationError(
            "mode='tts' requires non-empty text (the exact words to speak)"
        )
    speech: dict[str, Any] = {"text": spoken}
    for key in _AUDIO_TTS_PASSTHROUGH_INPUTS:
        if key in inputs:
            speech[key] = inputs[key]
    return speech


def _infer_video_mode(
    explicit_mode: str | None,
    inputs: dict[str, Any],
) -> str:
    """Infer the video generation mode."""
    if explicit_mode is not None:
        return explicit_mode

    has_image_ref = bool(inputs.get("image_ref"))
    has_image_end_ref = bool(inputs.get("image_end_ref"))

    if has_image_ref and has_image_end_ref:
        return "flf"
    if has_image_ref:
        return "i2v"
    if inputs.get("video_ref"):
        return "v2v"
    return "t2v"


def _resolve_execution(
    model_entry: Any,
    mode: str,
    explicit_execution: str | None,
    *,
    model: str,
    engine: str | None = None,
) -> str:
    """Validate or infer the execution backend for *(model, mode)*.

    ``engine`` names a local ComfyUI engine, so it is only meaningful for the
    ``local`` route: a managed operation runs on its provider and is refused
    here rather than silently dropping the selection.
    """
    mode_spec = model_entry.modes.get(mode)
    if mode_spec is None:
        available_modes = ", ".join(sorted(model_entry.modes))
        raise CapabilityValidationError(
            f"Model {model!r} does not support mode {mode!r}. "
            f"Available modes: {available_modes}"
        )

    backend_ids = list(mode_spec.backends.keys())
    if not backend_ids:
        raise CapabilityValidationError(
            f"Model {model!r} mode {mode!r} has no configured backends"
        )

    if explicit_execution is not None:
        if explicit_execution not in backend_ids:
            raise CapabilityValidationError(
                f"Execution {explicit_execution!r} is not available for "
                f"model {model!r} mode {mode!r}. "
                f"Available: {', '.join(sorted(backend_ids))}"
            )
        resolved = explicit_execution
        return _refuse_engine_for_managed(resolved, model=model, mode=mode, engine=engine)

    inference_backend_ids = [
        backend_id for backend_id in backend_ids if backend_id != "codex"
    ] or backend_ids
    if "local" in inference_backend_ids:
        return "local"
    if len(inference_backend_ids) == 1:
        return _refuse_engine_for_managed(
            inference_backend_ids[0], model=model, mode=mode, engine=engine,
        )

    raise CapabilityValidationError(
        f"Ambiguous execution for model {model!r} mode {mode!r}. "
        f"Available backends: {', '.join(sorted(backend_ids))}. "
        f"Please specify one explicitly via the 'execution' parameter."
    )


def _refuse_engine_for_managed(
    execution: str, *, model: str, mode: str, engine: str | None,
) -> str:
    """Return *execution*, refusing an engine selection that names another route.

    An engine selects the local ComfyUI engine that runs a workflow. A managed
    operation (or Codex) runs on its provider instead, so an engine flag cannot
    be honoured there: it is refused before any contact rather than dropped.
    """
    if engine is None or execution == "local":
        return execution
    raise CapabilityValidationError(
        f"entry {model!r} mode {mode!r} declares execution {execution!r}; "
        "an engine selects the local ComfyUI route",
        details={"entry": model, "mode": mode, "execution": execution, "engine": engine,
                 "valid_executions": ["local"]},
    )


CODEX_EXECUTION = "codex"


def _codex_catalog_free_entry(mode: str) -> Any:
    """The catalog-free entry for ``execution='codex'``.

    Codex drives its own ``image_generation`` tool, so no catalog ``(model, mode)``
    cell selects anything and a catalog model is not a Codex model. The entry
    therefore carries no catalog id, and receipts built from it record no catalog
    model. It exists only to declare the Codex backend for ``mode`` so execution
    resolution and admission run without a model.
    """
    from astrid.core.model_catalog.schema import BackendSpec, ModelEntry, ModeSpec

    mode_spec = ModeSpec(
        backends={CODEX_EXECUTION: BackendSpec(endpoint="codex/gpt-image")},
    )
    return ModelEntry(id="", modality="image", modes={mode: mode_spec})


def _resolve_invoke_project(
    *,
    out: Path | str | None,
    project: str | None,
    project_root: str | Path | None,
    client: Any | None = None,
    dry_run: bool = False,
) -> tuple[Path | str | None, str | None]:
    del project_root  # project roots discover packs; they never select ownership.
    import sys

    from astrid.core.project.guidance import (
        FIRST_PROJECT_NAME,
        FIRST_PROJECT_SLUG,
        format_first_project_dry_run_notice,
        format_first_project_notice,
        format_project_listing,
        format_project_required_guidance,
        selected_project,
    )

    selected, _source = selected_project(project)
    if selected is None:
        from astrid.sdk.invocation import _runtime_selected_project

        selected = _runtime_selected_project(client) if client is not None else _runtime_selected_project()
    if selected is None and client is not None:
        from astrid.sdk.pagination import paged_rows

        projects = getattr(client, "projects", None)
        if all(callable(getattr(projects, name, None)) for name in ("list", "create", "select")):
            def _starter(rows):
                return next((
                    row for row in rows
                    if isinstance(row, dict)
                    and (row.get("name") == FIRST_PROJECT_NAME or row.get("slug") == FIRST_PROJECT_SLUG)
                ), None)

            def _refusal(rows):
                message = format_project_required_guidance(operation="generation")
                listing = format_project_listing(rows)
                return f"{message}\n{listing}" if listing else message

            rows = paged_rows(projects.list)
            if rows is None:
                raise CapabilityPreconditionError(
                    format_project_required_guidance(operation="generation")
                )
            first = _starter(rows)
            if dry_run:
                # A dry run never creates or selects a project. An empty workspace is
                # not an error for a dry run: it says what a real run would create.
                if first is None and rows:
                    raise CapabilityPreconditionError(_refusal(rows))
                if first is None:
                    print(format_first_project_dry_run_notice(), file=sys.stderr)
                    return out, None
                selected = first.get("project_id") or first.get("id") or first.get("slug")
            elif first is None and rows:
                # Other projects exist and none is selected: a person chooses, Astrid does not.
                raise CapabilityPreconditionError(_refusal(rows))
            else:
                created = first is None
                if first is None:
                    made = projects.create(slug=FIRST_PROJECT_SLUG, name=FIRST_PROJECT_NAME)
                    if made.ok:
                        first = made.data.get("project", made.data) if isinstance(made.data, dict) else {}
                    else:
                        # Another generation may have created the starter first: adopt it.
                        relisted = paged_rows(projects.list)
                        first = _starter(relisted) if relisted is not None else None
                        if first is None:
                            raise CapabilityPreconditionError(made.error.message)
                        created = False
                ref = first.get("slug") or first.get("project_id") or first.get("id") or FIRST_PROJECT_SLUG
                chosen = projects.select(ref)
                if not chosen.ok:
                    raise CapabilityPreconditionError(chosen.error.message)
                selected = first.get("project_id") or first.get("id") or ref
                print(format_first_project_notice(created=created), file=sys.stderr)
    if selected is None:
        raise CapabilityPreconditionError(
            format_project_required_guidance(operation="generation")
        )
    return out, selected


@dataclass(frozen=True)
class _PreparedDestination:
    """One generate call's destination, parsed and resolved before admission (G4)."""

    value: Any
    """The typed :class:`~astrid.core.generation.destination.Destination`."""

    variant_context: dict[str, Any] | None
    """The lineage/publication context the Runtime settlement effect is built from."""

    def unwaited_block(self) -> dict[str, Any]:
        """The result block of a call that did not wait for settlement."""
        from astrid.core.generation.destination import TIMELINE_NOT_REQUESTED

        context = self.variant_context
        variant = (
            None if context is None else {
                "generation_id": context["generation_id"],
                "variant_id": None,
                "primary": context["primary_policy"],
            }
        )
        return {
            "variant": variant,
            "timeline": {"status": TIMELINE_NOT_REQUESTED, "clip_id": None,
                         "revision_id": None, "reason": None, "retry": None},
        }


def _destination_output_count(inputs: Mapping[str, Any]) -> int:
    """How many outputs this request publishes; a destination places exactly one."""
    try:
        return int(inputs.get("count", 1))
    except (TypeError, ValueError):
        return 0


def _apply_destination(result: Any, prepared: _PreparedDestination | None, *, client: Any,
                       task_id: str | None = None) -> Any:
    """Attach the ``destination`` result block, landing its timeline step (G4).

    The generation is settled by now and is never rolled back: a refused or
    conflicting timeline commit is reported inside the block, with the exact
    ``generate land`` command that retries it.
    """
    if prepared is None:
        return result
    block = prepared.unwaited_block()
    if task_id:
        from astrid.core.generation import destination as destinations

        try:
            block = destinations.land(client, task_id, prepared.value)
        except AstridSDKError as error:
            details = getattr(error, "details", None)
            code = details.get("code") if isinstance(details, Mapping) else None
            block = {"variant": block["variant"], "timeline": {
                "status": destinations.TIMELINE_FAILED, "clip_id": None, "revision_id": None,
                "reason": code or destinations.TIMELINE_EDIT_FAILED, "retry": None,
            }}
    # ``InvocationResult`` is frozen, so set its declared ``destination`` field directly.
    object.__setattr__(result, "destination", block)
    return result


def _prepare_destination(destination: Any, *, client: Any, project: str | None, modality: str,
                         output_count: int, wait: bool) -> _PreparedDestination:
    """Parse, resolve and preflight one call's ``destination``, read-only (G4).

    Every check runs before admission, so a refusal here leaves no run, no task
    row and no timeline flight behind. ``wait=False`` is refused with a timeline
    part (D5): the placement needs the settled result, and ``generate land`` is
    the one call that retries it.
    """
    from astrid.core.generation import destination as destinations

    parsed = destinations.parse(destination)
    if parsed.timeline is not None and not wait:
        timeline, track, at = parsed.timeline["timeline"], parsed.timeline["track"], parsed.timeline["at"]
        raise CapabilityValidationError(
            "a timeline destination is applied once the result lands, which wait=False skips; "
            f"run it, then retry just the placement with `astrid generate land TASK_ID "
            f"--timeline {timeline} --track {track} --at {at}`",
            details={"code": "timeline_destination_requires_wait"},
        )
    variant_context = destinations.resolve_variant(client, project, parsed)
    destinations.preflight_timeline(
        client, project, parsed, modality=modality, output_count=output_count)
    return _PreparedDestination(value=parsed, variant_context=variant_context)


def _validate_catalog_target_request(*, registry, candidate, mode, modality, inputs):
    """Keep matrix and input validation ahead of qualification and target probes."""
    from astrid.core.generation.preflight import validate_generation_request
    mode_spec = candidate.modes.get(mode)
    spec = mode_spec.backends.get('local') if mode_spec is not None else None
    from astrid.core.generation.backends.vibecomfy import VibeComfyBackend
    translation = getattr(spec, 'param_map', None) or VibeComfyBackend.DEFAULT_PARAM_MAP.get(mode, {})
    required_inputs = {**inputs}
    for canonical, public in translation.items():
        if canonical not in required_inputs and public in inputs:
            required_inputs[canonical] = inputs[public]
    validate_generation_request(registry, model=candidate.id, mode=mode,
                                execution="local", inputs=required_inputs, modality=modality)
    return translation


def _prepare_catalog_target_workflow(*, registry: Any, candidate: Any, mode: str,
                                     modality: str, inputs: dict[str, Any],
                                     target_client: Any, backend: Any, retain_source=None,
                                     defer_target: bool = False, align: str = "check",
                                     reuse_default_registry: bool = False):
    """Shared installed-catalog resolution and binding, without admission."""
    from astrid.core.generation.preflight import require_generation_target_readiness
    if not defer_target:
        timed_call("target check", require_generation_target_readiness, candidate, mode, target_client)
    translation = _validate_catalog_target_request(
        registry=registry, candidate=candidate, mode=mode, modality=modality, inputs=inputs)
    prepare = backend.prepare_catalog_workflow
    kwargs = dict(resolve_target=target_client is not None,
        **({'retain_source': retain_source} if retain_source is not None else {}),
        **({'align': 'trust'} if align == 'trust' else {}),
    )
    from astrid.core.generation.backends.vibecomfy import VibeComfyBackend
    if (type(backend) is VibeComfyBackend
            and reuse_default_registry
            and getattr(registry, '_astrid_default_generation_registry', False)
            and _backend_accepts_keyword(prepare, 'registry')):
        kwargs['registry'] = registry
    workflow, plan, schema = prepare(candidate, mode, inputs, **kwargs)
    from astrid.core.generation.entries import apply_workflow_inputs
    workflow, bindings, assets = apply_workflow_inputs(workflow, mode=mode, values=inputs,
        param_map=translation)
    if bindings['unbound']:
        raise ValueError('workflow has no binding for requested controls: ' + ', '.join(bindings['unbound']))
    return workflow, {**(plan or {}), **bindings}, schema, assets


def _prepare_verified_image_recipe(*, inputs: dict[str, Any], target_client: Any,
                                   model_root: Any) -> bytes:
    """Freeze the installed image producer for its host's private control receiver.

    This is an implementation helper, not an authority entrypoint. Its target
    client and model root must come from the receiving host's retained state;
    neither is decoded from creative inputs. It never invokes the facade.
    """
    import base64
    import hashlib
    import json
    import math
    import secrets
    from tempfile import TemporaryDirectory

    from vibecomfy.model_assets import _referenced_model_values
    from vibecomfy.workflow_bundle import emit_bundle

    from astrid.core.generation.backends.comfy_target import ComfyTargetClient
    from astrid.core.generation.backends.vibecomfy import VibeComfyBackend
    from astrid.core.generation.features import backend_descriptors_from_pack
    from astrid.core.generation.model_root import (
        ModelRootBinding,
        validate_model_root_binding,
    )
    from astrid.core.model_catalog import registry as catalog
    from astrid.core.model_catalog.schema import validate_registry_with_backends
    from astrid.core.model_catalog.taxonomy import GenerationTaxonomyRegistry
    from astrid.core.pack import load_pack_manifest

    def canonical(value: Any) -> bytes:
        return json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False).encode("utf-8")

    allowed = {"prompt", "negative_prompt", "seed", "count", "size", "steps", "guidance_scale"}
    if type(inputs) is not dict or set(inputs) - allowed:
        raise CapabilityValidationError("private image preparation accepts only creative scalar controls")
    if not isinstance(inputs.get("prompt"), str) or not inputs["prompt"].strip():
        raise CapabilityValidationError("private image preparation requires a nonblank prompt")
    if any(not isinstance(inputs[key], str) for key in ("prompt", "negative_prompt", "size") if key in inputs):
        raise CapabilityValidationError("private image text controls must be strings")
    if any(len(inputs[key].encode("utf-8")) > 65536 for key in ("prompt", "negative_prompt", "size") if key in inputs):
        raise CapabilityValidationError("private image text control exceeds its bound")
    if "size" in inputs:
        import re
        if re.fullmatch(r"[1-9][0-9]{0,4}x[1-9][0-9]{0,4}", inputs["size"]) is None:
            raise CapabilityValidationError("private image size must be an explicit positive WxH")
    for key in ("seed", "count", "steps"):
        if key in inputs and type(inputs[key]) is not int:
            raise CapabilityValidationError(f"private image {key} must be an integer")
    if inputs.get("count", 1) != 1 or not 1 <= inputs.get("steps", 1) <= 1000:
        raise CapabilityValidationError("private image preparation requires count=1 and bounded positive steps")
    if "guidance_scale" in inputs and (
        type(inputs["guidance_scale"]) not in (int, float)
        or not math.isfinite(inputs["guidance_scale"])
        or not 0 <= inputs["guidance_scale"] <= 1000
    ):
        raise CapabilityValidationError("private image guidance must be finite and bounded")
    seed = inputs.get("seed", -1)
    if seed < -1 or seed >= 2**64:
        raise CapabilityValidationError("private image seed must be -1 or an unsigned 64-bit integer")
    effective = dict(inputs, seed=secrets.randbits(64) if seed == -1 else seed, count=1)
    if type(target_client) is not ComfyTargetClient or type(model_root) is not ModelRootBinding:
        raise CapabilityValidationError("private image preparation requires retained host target and model root")
    bound_root = validate_model_root_binding(model_root.as_dict(), verify_files=True)
    # Read only shipped metadata; do not discover user/project pack extensions.
    shipped_generation = load_pack_manifest(
        Path(__file__).resolve().parents[1] / "packs" / "generation" / "pack.yaml"
    )
    taxonomy = GenerationTaxonomyRegistry(
        backend_descriptors=backend_descriptors_from_pack(shipped_generation)
    )
    registry = catalog.ModelRegistry(validate_registry_with_backends(catalog._load_yaml(
        Path(catalog.__file__).with_name("models.yaml"),
    ), taxonomy_registry=taxonomy))
    preferred = ("qwen-image-2.1-turbo", "z-image", "qwen-image-2512")
    candidates = [entry for entry in registry.list_by_modality("image")
                  if "t2i" in entry.modes and _local_template(entry, "t2i")]
    candidates.sort(key=lambda entry: (preferred.index(entry.id) if entry.id in preferred else len(preferred), entry.id))
    if not candidates:
        raise CapabilityValidationError("installed catalog has no local image producer")
    selected = candidates[0]  # Preparation errors never select another candidate.
    workflow, plan, schema, _assets = _prepare_catalog_target_workflow(
        registry=registry, candidate=selected, mode="t2i", modality="image",
        inputs=effective, target_client=target_client,
        backend=VibeComfyBackend(target_client=target_client),
    )
    if schema is None or not isinstance(plan, dict) or not plan.get("roles"):
        raise CapabilityValidationError("private image producer has no resolved target model authority")
    metadata = getattr(workflow, "metadata", {})
    declared_root = metadata.get("models_root")
    if declared_root is not None and str(declared_root) != str(bound_root.path):
        raise CapabilityValidationError("producer workflow redirects the retained model root")
    inventory = {(item["subdir"], item["name"]): item for item in bound_root.inventory}
    model_references = []
    for reference in _referenced_model_values(workflow):
        value, subdir = reference["value"], reference["subdir"]
        path = Path(subdir) / value
        if ("\\" in value or "\\" in subdir or path.is_absolute()
                or path.as_posix() != (subdir + "/" if subdir else "") + value
                or any(part in {".", ".."} for part in path.parts)):
            raise CapabilityValidationError("producer model reference is not an exact relative inventory path")
        record = inventory.get((path.parent.as_posix() if path.parent != Path(".") else "", path.name))
        if record is None:
            raise CapabilityValidationError("producer model reference is absent from the retained model-root inventory")
        model_references.append({**reference, "inventory": dict(record)})
    if not model_references:
        raise CapabilityValidationError("producer has no verifiable model references")
    spec = selected.modes["t2i"].backends["local"]
    for role, declaration in spec.model_roles.items():
        matches = [ref for ref in model_references if ref["class_type"] == declaration.node_class
                   and ref["field"] == declaration.input and ref["value"] == plan["roles"].get(role)]
        if len(matches) != 1:
            raise CapabilityValidationError("resolved producer role is absent or ambiguous in the frozen workflow")
    workflow_inputs = {name: {"node_id": item.node_id, "field": item.field, "value": item.value}
                       for name, item in sorted(workflow.inputs.items())}
    param_map = dict(spec.param_map or VibeComfyBackend.DEFAULT_PARAM_MAP["t2i"])
    control_bindings = {key: (["width", "height"] if key == "size" else [param_map[key]])
                        for key in effective if key != "count" and key in param_map}
    with TemporaryDirectory(prefix="astrid-private-image-recipe-") as scratch:
        root = Path(scratch)
        bundle = timed_call("workflow emission", emit_bundle, workflow, root / "workflow.py", {"operation": "authored"})
        bundle.require_canonical_authority("private verified image preparation")
        approval = bundle.compile(schema_provider=schema, models_root=bound_root.path)
        detached = approval.to_dict()
        member_bytes = {"workflow.py": (root / "workflow.py").read_bytes(),
                        "workflow.vibe.json": (root / "workflow.vibe.json").read_bytes(),
                        "source.json": canonical(detached["ui_projection"])}
        result = {"version": "astrid.private-image-recipe/v1", "entry": selected.id,
                  "modality": "image", "mode": "t2i", "template": spec.template,
                  "template_hash": spec.template_hash,
                  "effective_inputs": effective, "workflow_inputs": workflow_inputs,
                  "control_bindings": control_bindings, "resolved_randomness": {"seed": effective["seed"]},
                  "resolution": plan, "model_root": bound_root.as_dict(),
                  "model_references": model_references, "approval": detached,
                  "members": {name: {"sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
                                      "size": len(data), "bytes_base64": base64.b64encode(data).decode("ascii")}
                              for name, data in member_bytes.items()}}
        frozen = canonical(result)
    if len(frozen) > 768 * 1024:
        raise CapabilityValidationError("private image recipe exceeds its response bound")
    return frozen


def _no_prompt_check(**_: Any) -> None:
    return None


def _video_prompt_check(*, model: Any, entry: Any, inputs: dict[str, Any]) -> None:
    if _prompt_only_video(model=model, entry=entry, inputs=inputs):
        raise GenerationInputError(
            "Prompt-only video requires a reference. "
            "Use --image-ref for a video reference, or see 'generate list --kind video'."
        )


def _image_resolve_mode(sdk_module: Any, *, model: Any, mode: Any, execution: Any, inputs: dict[str, Any],
                        entry_lookup: Any = None, **_: Any) -> tuple[Any, bool]:
    resolved_mode = sdk_module._infer_image_mode(mode, inputs)
    explicit_openai = execution == "openai" or (
        isinstance(model, str) and model.startswith("gpt-image")
    )
    if explicit_openai and mode is None and inputs.get("image_ref"):
        resolved_mode = "edit"
    if model is not None and mode is None and inputs.get("image_ref"):
        from astrid.core.generation.entries import find_entry
        manifest = entry_lookup(model) if entry_lookup is not None else timed_call("entry lookup", find_entry, model)
        if manifest is not None and "edit" in manifest["modes"] and "i2i" not in manifest["modes"]:
            resolved_mode = "edit"
    return resolved_mode, explicit_openai


def _video_resolve_mode(sdk_module: Any, *, mode: Any, inputs: dict[str, Any], resume: bool,
                        recovery_path: Any, placement: Any, **_: Any) -> tuple[Any, bool]:
    from astrid.core.generation.placement import is_runpod_placement

    if resume or recovery_path is not None and not is_runpod_placement(placement):
        raise CapabilityValidationError("video recovery is supported only for RunPod jobs")
    return sdk_module._infer_video_mode(mode, inputs), False


def _audio_resolve_mode(sdk_module: Any, *, mode: Any, **_: Any) -> tuple[Any, bool]:
    # The single model mode is resolved after the model lookup (see _audio_finish_mode).
    return mode, False


def _image_finish_mode(sdk_module: Any, *, mode: Any, resolved_mode: Any, explicit_openai: bool,
                       **_: Any) -> Any:
    if mode is None and resolved_mode in sdk_module._EXPLICIT_ONLY_IMAGE_MODES and not explicit_openai:
        raise CapabilityValidationError(
            f"Mode {resolved_mode!r} requires an explicit 'mode' argument"
        )
    return resolved_mode


def _audio_finish_mode(sdk_module: Any, *, model: Any, model_entry: Any, mode: Any, **_: Any) -> Any:
    if mode is not None:
        return mode
    # Audio models currently expose one canonical mode (music). Infer it
    # when omitted so the facade remains ergonomic while still validating
    # the resolved model -> mode -> backend cell.
    if len(model_entry.modes) == 1:
        return next(iter(model_entry.modes))
    available_modes = ", ".join(sorted(model_entry.modes))
    raise CapabilityValidationError(
        f"Ambiguous audio mode for model {model!r}. "
        f"Available modes: {available_modes}. Please specify mode."
    )


def _no_target_mode_check(**_: Any) -> None:
    return None


def _audio_target_mode_check(*, mode: Any, **_: Any) -> None:
    if mode is None:
        raise CapabilityValidationError('mode is required for audio generation with placement')


def _no_explicit_target_check(**_: Any) -> None:
    return None


def _audio_explicit_target_check(*, recovery_path: Any, resume: bool, wait: bool, **_: Any) -> None:
    if recovery_path is not None or resume or not wait:
        raise CapabilityValidationError('audio recovery and no-wait require an explicit placement')


def _no_recipe_check(**_: Any) -> None:
    return None


def _image_recipe_check(*, inputs: dict[str, Any], model: Any, resolved_mode: Any, resolved_execution: Any,
                        **_: Any) -> None:
    recipe = inputs.get("shot_generation_recipe")
    if recipe is None:
        return
    from astrid.packs.generation.actions.generate_image.task_adapter import (
        GenerateImageAdapterError,
        validate_shot_generation_recipe,
    )

    try:
        validate_shot_generation_recipe(
            recipe,
            model=model,
            mode=resolved_mode,
            execution=resolved_execution,
            resolved_settings=inputs,
        )
    except GenerateImageAdapterError as exc:
        raise CapabilityValidationError(str(exc)) from exc


def _image_required_features(*, resolved_mode: Any, inputs: dict[str, Any]) -> tuple[str, ...]:
    # Image keeps its historic deferred prompt validation (executor-owned prompt
    # semantics, including prompt-less upscale), so it requires no features.
    return ()


def _video_required_features(*, resolved_mode: Any, inputs: dict[str, Any]) -> tuple[str, ...]:
    # FLF's defining frame pair is rejected before dry-run/live invocation.
    if resolved_mode == "flf" and (inputs.get("image_ref") is not None or inputs.get("image_end_ref") is not None):
        return ("image_ref", "image_end_ref")
    return ()


def _audio_required_features(*, resolved_mode: Any, inputs: dict[str, Any]) -> None:
    # None lets validation use the mode's own declared requirements.
    return None


def _speech_invoke(facade: Any, *, inputs: dict[str, Any], client: Any, out: Any, project: Any,
                   project_root: Any, extra_pack_roots: Any, banodoco_config: Any, active_theme: Any,
                   include_missing_roots: bool, brief: Any, dry_run: bool, check_binaries: bool,
                   python_exec: Any, verbose: bool, argv: Any) -> Any:
    speech_inputs = _speech_inputs_from_audio_request(inputs)
    invoke_out, invoke_project = _resolve_invoke_project(
        client=client,
        out=out,
        project=project,
        project_root=project_root,
        dry_run=dry_run,
    )
    result = facade._invoke(
        "generation.generate_speech",
        kind="executor",
        client=client,
        project_root=project_root,
        extra_pack_roots=extra_pack_roots,
        banodoco_config=banodoco_config,
        active_theme=active_theme,
        include_missing_roots=include_missing_roots,
        out=invoke_out,
        project=invoke_project,
        inputs=speech_inputs,
        brief=brief,
        dry_run=dry_run,
        check_binaries=check_binaries,
        python_exec=python_exec,
        verbose=verbose,
        argv=argv,
    )
    if dry_run:
        return result
    return _reconstruct_generation_result(result)


@dataclass(frozen=True)
class _MediaKind:
    """What differs between image, video and audio. The one media body only reads these rules."""

    capability: str
    retire_inputs_first: bool
    check_prompt: Any
    resolve_mode: Any
    finish_mode: Any
    check_target_mode: Any
    check_explicit_target: Any
    speech_mode: str | None
    check_recipe: Any
    required_features: Any


_MEDIA_KINDS: dict[str, _MediaKind] = {
    "image": _MediaKind(
        capability="generation.generate_image", retire_inputs_first=False,
        check_prompt=_no_prompt_check, resolve_mode=_image_resolve_mode, finish_mode=_image_finish_mode,
        check_target_mode=_no_target_mode_check, check_explicit_target=_no_explicit_target_check,
        speech_mode=None, check_recipe=_image_recipe_check, required_features=_image_required_features,
    ),
    "video": _MediaKind(
        capability="generation.generate_video", retire_inputs_first=False,
        check_prompt=_video_prompt_check, resolve_mode=_video_resolve_mode,
        finish_mode=lambda sdk_module, *, resolved_mode, **_: resolved_mode,
        check_target_mode=_no_target_mode_check, check_explicit_target=_no_explicit_target_check,
        speech_mode=None, check_recipe=_no_recipe_check, required_features=_video_required_features,
    ),
    "audio": _MediaKind(
        capability="generation.generate_audio", retire_inputs_first=True,
        check_prompt=_no_prompt_check, resolve_mode=_audio_resolve_mode, finish_mode=_audio_finish_mode,
        check_target_mode=_audio_target_mode_check, check_explicit_target=_audio_explicit_target_check,
        speech_mode="tts", check_recipe=_no_recipe_check, required_features=_audio_required_features,
    ),
}


@dataclass(frozen=True)
class GenerationFacade:
    """Public typed entrypoint for generation executors."""

    sdk_module_name: str = "astrid.sdk"

    def list(self, *, kind=None):
        from astrid.core.generation.listing import generation_rows
        return generation_rows(kind)

    @_generation_boundary
    def launch(self, *, placement='auto', engine='comfyui', consent=(), timeout=10.0,
               project_root=None):
        """Launch/re-probe one selected human ComfyUI with fresh user_env consent.

        Return the ordinary readiness envelope, including manual-start guidance
        on failure. Never save consent or health, discover a fallback, or admit
        a generation task. URL/env overrides resolve without prior launch facts.
        """
        from astrid.core.generation import targets
        from astrid.core.generation.target_launch import launch_target

        _generation_controls(engine=engine, consent=consent)
        _refuse_unbindable_engine(engine, site='launch')
        from astrid.core.generation.placement import is_runpod_placement
        if is_runpod_placement(placement):
            raise GenerationInputError('launch requires a selected local human ComfyUI')
        try:
            selection = targets.resolve_target(placement, repo=project_root)
        except (ValueError, OSError) as exc:
            raise GenerationInputError(str(exc)) from exc
        return launch_target(selection, consent=consent, timeout=timeout).readiness

    @_generation_boundary
    def targets(self, *, placement='auto', engine='comfyui', save=False, inputs=None,
                project_root=None, client=None, through='compatible',
                compute_device=None, compute_backend='cuda', required_operations=None):
        """Inspect endpoint readiness by default; explicitly opt into selected compute.

        The compute check neither saves a target nor grants install consent.
        """
        from astrid.core.generation import targets
        from astrid.core.generation.entries import merge_input_values
        from astrid.core.generation.preflight import readiness_envelope
        try:
            if through not in ('compatible', 'computes'):
                raise ValueError('targets supports through=compatible or computes')
            if (through == 'compatible' and (compute_device is not None or required_operations is not None
                                             or compute_backend != 'cuda')):
                raise ValueError('compute parameters require through=computes')
            if save and through == 'computes':
                raise ValueError('compute inspection cannot save a target')
            if targets.canonical_engine(engine) != 'comfyui':
                raise ValueError('Phase 1 targets support only comfyui')
            updates = merge_input_values(inputs if inputs is not None else {})
            from astrid.core.generation.placement import is_runpod_placement
            if is_runpod_placement(placement):
                if through == 'computes':
                    raise ValueError('local target inspection cannot probe a RunPod target')
                if save:
                    allowed = {'gpu_types', 'datacenter_id', 'volume', 'image', 'idle_timeout_seconds',
                               'provider_account_ref', 'credential_ref'}
                    if updates.keys() - allowed:
                        raise ValueError('unsupported RunPod preference: ' + ', '.join(sorted(updates.keys() - allowed)))
                    from astrid.core.generation import settings as generation_settings

                    def write(document):
                        preferences = document['machines'].setdefault('runpod', {})
                        for name, value in updates.items():
                            if value is None:
                                preferences.pop(name, None)
                            else:
                                preferences[name] = value
                    generation_settings.update(write, client)
                elif updates:
                    raise ValueError('provider inputs require --save')
                payload = readiness_envelope()
                from astrid.core.generation import settings as generation_settings
                payload['preferences'] = generation_settings.machine_policy('runpod', client) or {}
                if not save and client is not None:
                    payload['target'] = _runpod_status(client=client, include_quote=False)
                return payload
            if updates:
                raise ValueError('local target input updates are not supported; select an explicit URL')
            from astrid.core.generation import listing as generation_listing
            # Legacy TOML save must never copy the Runtime placement default.
            # Inspect the very same selection that may be saved; discovery is not a binding.
            selection = (targets.resolve_target(placement, repo=project_root) if save
                         else generation_listing.target_selection(client, placement, repo=project_root))
            if save and not selection.bound:
                raise ValueError('select an explicit target before saving discovered defaults')
            record = selection.record
            if record is None and placement == 'managed':
                record = targets.TargetRecord(owner='astrid')
            if save and record is None:
                raise ValueError('select an explicit target before saving')
            if record is not None and record.owner == 'human' and record.endpoint:
                from astrid.core.generation import preflight
                selection, ladder, installation, choices = preflight.inspect_existing_selection(selection)
                record = selection.record
                stop = preflight.ladder_stop(ladder)
                if save and stop is not None and stop["reason"] in {
                    "not_this_install", "cannot_tell_which_install", "not_comfyui",
                    "several_installs", "discovery_incomplete", "not_supported_here",
                    "installation_access_denied",
                }:
                    raise ValueError("refusing to save an unidentified ComfyUI target: " + stop["reason"])
                action = preflight.ladder_next_action(
                    ladder, url=record.endpoint if record else None,
                    installation=installation, choices=choices, bound=selection.bound,
                )
                if through == 'computes':
                    compute_selection = preflight.compute_selection(selection)
                    ladder = preflight.observe_compute_rung(
                        ladder, compute_selection, device=compute_device, backend=compute_backend,
                        required_operations=required_operations,
                    )
                    # Only a fresh, still-selected record may support a positive rung.
                    # Discovery remains unbound and earlier stops retain their action.
                    if preflight.ladder_stop(ladder) is None:
                        current = generation_listing.target_selection(client, placement, repo=project_root)
                        if current != selection or preflight.compute_selection(current) != compute_selection:
                            ladder = preflight.with_rung(
                                ladder, "computes", "unchecked", reason="compute_selection_changed",
                                message="The selected target changed during compute observation; select it again.",
                            )
                    action = preflight.compute_next_action(
                        ladder, prior_action=action, placement=placement, device=compute_device,
                        backend=compute_backend, required_operations=required_operations,
                    )
                payload = readiness_envelope(target=record, ladder=ladder, next_action=action)
                payload["summary"] = preflight.ladder_summary(
                    ladder, url=record.endpoint if record else None, installation=installation,
                )
            else:
                if through == 'computes':
                    raise ValueError('compute inspection requires a selected attached endpoint')
                payload = readiness_envelope(target=record)
            # Legacy explicit --save retains its TOML writer, but only after
            # the identity guard. The new attach action uses Runtime placement.
            if save:
                targets.save_target(record)
            payload['placement'] = generation_listing.placement_block(selection)
            return payload
        except (ValueError, OSError) as exc:
            raise GenerationInputError(str(exc)) from exc

    @_generation_boundary
    def defaults(self, *, client=None):
        """Every ``(kind, mode)`` slot with its resolved entry, its source and the other candidates."""
        from astrid.core.generation import defaults as generation_defaults
        return generation_defaults.listing(client)

    @_generation_boundary
    def set_default(self, kind, mode, entry, *, pack=None, client=None):
        """Pin ``entry`` as the default for ``kind``/``mode``; refuses an entry that cannot fill the slot."""
        from astrid.core.generation import defaults as generation_defaults
        _, previous = generation_defaults.set_default_reporting(kind, mode, entry, pack=pack, client=client)
        return {**generation_defaults.listing(client), "previous": previous,
                "restore": generation_defaults.restore_command(kind, mode, previous,
                                                                generation_defaults.known_entries())}

    @_generation_boundary
    def unset_default(self, kind, mode, *, client=None):
        """Remove the user's pin for ``kind``/``mode``; the highest-priority pack default applies again."""
        from astrid.core.generation import defaults as generation_defaults
        generation_defaults.unset_default(kind, mode, client=client)
        return generation_defaults.listing(client)

    @_generation_boundary
    def describe(self, entry: str | None = None, *, workflow=None, mode=None,
                 placement=None, engine='comfyui', client=None, max_hourly_usd=None,
                 datacenter=None, fresh_claim=False):
        from astrid.core.generation.entries import describe_entry, describe_workflow
        if placement is not None:
            _generation_controls(engine=engine, consent=())
            _refuse_unbindable_engine(engine, site='a RunPod target describe')
            from astrid.core.generation import placement as placements
            resolved = placements.validate_placement(placements.resolve_placement(
                placements.request_from_selector(placement), client=client))
            from astrid.core.generation.placement import is_runpod_placement
            if not is_runpod_placement(resolved) or entry is not None or workflow is not None:
                raise GenerationInputError('target describe requires only placement=runpod')
            preferences = _runpod_job_preferences(_runpod_preferences(client), datacenter)
            if resolved.policy.gpu_types:
                preferences['gpu_types'] = list(resolved.policy.gpu_types)
            from astrid.packs.runpod.target_selection import (
                RunPodPreferences,
                _number,
                policy_consent_digest,
            )

            if max_hourly_usd is not None:
                max_hourly_usd = _number(max_hourly_usd, "hourly USD ceiling")
            description = _runpod_status(client=client, include_quote=True, preferences=preferences, fresh_claim=fresh_claim)
            description["waiting_policy"] = {
                "preferences": preferences, "max_hourly_usd": max_hourly_usd,
                "policy_digest": (policy_consent_digest(RunPodPreferences.from_mapping(preferences), max_hourly_usd)
                                  if max_hourly_usd is not None else None),
                "claim_command": "astrid machines claim",
            }
            return description
        if bool(entry) == bool(workflow):
            raise GenerationInputError('describe requires an entry or a workflow')
        if entry:
            from astrid.core.generation.entries import describe_grouped
            try:
                grouped = describe_grouped(entry, mode, client=client)
            except ValueError as exc:
                raise GenerationInputError(str(exc)) from exc
            if grouped is not None:
                return grouped
        return describe_entry(entry, mode=mode) if entry else describe_workflow(Path(workflow), mode=mode)

    @_generation_boundary
    def claim(self, *, consent, requested_idle_seconds, placement='runpod', datacenter=None, client=None, wait=True):
        """Claim one machine through the running host, using saved storage."""
        from astrid.core.generation import placement as placements
        resolved = placements.validate_placement(placements.resolve_placement(
            placements.request_from_selector(placement), client=client))
        if resolved.kind != 'runpod':
            raise GenerationInputError('claim requires RunPod placement')
        preferences = _runpod_job_preferences(_runpod_preferences(client), datacenter)
        if resolved.policy.gpu_types:
            preferences['gpu_types'] = list(resolved.policy.gpu_types)
        return _runpod_operation('claim', client=client, wait=wait, preferences=preferences,
                                 consent=consent, requested_idle_seconds=requested_idle_seconds)

    @_generation_boundary
    def keep(self, *, machine_id, consent, until_release=False, client=None, wait=False,
             timeout_seconds=300.0):
        """Keep the exact rented RunPod machine with fresh paid consent."""
        return _runpod_operation('keep', client=client, wait=wait, machine_id=machine_id,
                                 consent=consent, until_release=until_release,
                                 timeout_seconds=timeout_seconds)

    @_generation_boundary
    def release(self, *, engine: str, placement: str, machine_id=None, client=None, wait=False):
        """Release a managed engine through its verified owner; never HTTP free an unowned target.

        Attached or unmanaged targets are refused and never receive an HTTP free.
        The owned managed engine is verified as the registered loopback owner, then
        released through the existing native unload path (CheckoutServerAdapter.release).
        """
        from astrid.core.generation.placement import is_runpod_placement
        from astrid.core.generation.preflight import generation_error
        from astrid.core.generation.targets import canonical_engine
        if is_runpod_placement(placement):
            return _runpod_operation('release', client=client, wait=wait, machine_id=machine_id)
        if canonical_engine(engine) != 'comfyui':
            raise GenerationInputError('Phase 1 release supports only comfyui')
        if machine_id is not None:
            raise GenerationInputError('machine id release requires runpod placement')
        bridge = getattr(client, 'release_generation', None)
        if not callable(bridge):
            raise generation_error(ValueError('The bound host release owner is unavailable'),
                code='missing_dependency', details={'field': 'target'},
                fixes=[{'argv': ['astrid', 'generate', 'targets', '--placement', placement],
                        'scope': 'read_only', 'details': {}}])
        result = bridge(engine='comfyui', target=placement, wait=wait)
        if isinstance(result, dict) and result.get('ok') is False:
            raise generation_error(ValueError(str(result.get('reason') or 'release was not proven')),
                code='release_not_proven', details={'field': 'target'})
        return result

    def _invoke(self, capability_id: str, /, **kwargs: Any) -> Any:
        sdk_module = importlib.import_module(self.sdk_module_name)
        # GenerationResult reconstruction requires terminal task readback;
        # the low-level invoke() default remains admission-only for callers
        # that intentionally manage waiting themselves.
        kwargs.setdefault("wait", True)
        return sdk_module.invoke(capability_id, **kwargs)

    def __getattr__(self, name: str) -> Any:
        """Resolve a plugin-registered generation verb by *name*."""
        from astrid.core.generation.verbs import (
            get_verb,
            list_verbs,
            load_generation_verb_plugins,
        )

        load_generation_verb_plugins()

        try:
            return get_verb(name)
        except KeyError:
            known = list_verbs()
            hint = f" Available plugin verbs: {', '.join(known)}." if known else ""
            raise AttributeError(
                f"'GenerationFacade' has no attribute {name!r}. "
                f"Built-in methods: image, audio, video, workflow.{hint}"
            ) from None

    @_generation_boundary
    def workflow(
        self, *,
        workflow: WorkflowFile | None = None,
        placement: str | None = None,
        destination: Mapping[str, Any] | None = None,
        inputs: Mapping[str, Any] | None = None,
        mode: str | None = None,
        engine: str | None = None,
        consent: tuple[str, ...] = (),
        placement_policy: Mapping[str, Any] | None = None,
        python: WorkflowFile | None = None,
        companion: WorkflowFile | None = None,
        source: WorkflowFile | None = None,
        source_video: WorkflowFile | None = None,
        source_video_node: str | None = None,
        source_video_widget: str | None = None,
        managed_assets: WorkflowFile | None = None,
        entry_inputs: WorkflowFile | None = None,
        workflow_inputs: str | None = None,
        after_outputs_job: str | None = None,
        comfy_url: str | None = None,
        comfy_output_dir: str | None = None,
        generation_intent: Mapping[str, Any] | None = None,
        out: Path | str | None = None,
        project: str | None = None,
        client: WorkflowInvocationClient | None = None,
        execution_request: ExecutionRequest | Mapping[str, Any] | None = None,
        idempotency_context: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
        variant_context: Mapping[str, Any] | None = None,
        recovery_path: Path | str | None = None,
        resume: bool = False,
        wait: bool = True,
        read_managed_outputs: bool = True,
        timeout_seconds: float = 3600.0,
        poll_seconds: float = 1.0,
        project_root: str | Path | None = None,
        extra_pack_roots: tuple[str, ...] = (),
        banodoco_config: Any | None = None,
        active_theme: str | Path | None = None,
        include_missing_roots: bool = False,
        brief: Path | str | None = None,
        dry_run: bool = False,
        check_binaries: bool = False,
        python_exec: str | None = None,
        verbose: bool = False,
        argv: tuple[str, ...] = (),
        align: str | None = None,
    ) -> InvocationResult:
        """Invoke the existing workflow action through the supplied client.

        Omitted domain values stay omitted so the action owns its defaults.
        """
        controls = _generation_controls(engine=engine, consent=consent)
        _reject_claim_controls(inputs or {})
        if destination is not None:
            # Plan 37: the workflow route carries the same destination as the one
            # ``generate``; it is resolved and checked read-only before admission.
            if placement is None:
                raise CapabilityValidationError("a destination requires an explicit placement")
            controls['destination'] = destination
        if placement is not None:
            from astrid.core.generation.entries import resolve_workflow_inputs
            if align is not None:
                controls['align'] = _align_mode(align)
            if not isinstance(workflow, (str, Path)) or python is not None or companion is not None:
                raise GenerationInputError('target workflow requires one local workflow path')
            if inputs is not None and not isinstance(inputs, Mapping):
                raise GenerationInputError('workflow inputs must be an object')
            if any(value is not None for value in (
                    execution_request, source, source_video, source_video_node,
                    source_video_widget, managed_assets, entry_inputs, workflow_inputs, comfy_url,
                    comfy_output_dir, generation_intent, placement_policy)):
                raise GenerationInputError('a target workflow cannot replace explicit prepared binding or managed source controls')
            source_controls: dict[str, Any] = {'client': client, 'project': project, 'out': out,
                               'project_root': project_root}
            with _snapshot_generation_workflow(Path(workflow)) as frozen:
                from astrid.core.generation.availability import require_bundled_workflow_available
                original = Path(workflow).expanduser().resolve()
                if original.is_dir():
                    original = original / 'workflow.py'
                require_bundled_workflow_available(frozen, source_path=original)
                admitted = _admit_generation_placement(
                    placement, dry_run=dry_run, client=client, project_root=project_root,
                    extra_pack_roots=extra_pack_roots)
                retained_source = None
                if not dry_run and not admitted.approval_ref:
                    original_source = frozen.with_name('source.json') if frozen.suffix == '.py' else frozen
                    if not original_source.is_file():
                        original_source = frozen
                    retained_source = timed_call("source retention", _retain_generation_source, original_source, source_controls)
                    project, out = source_controls['project'], source_controls['out']
                try:
                    # An attached ComfyUI's own schema names a saved workflow's custom-node inputs, as the run reads them.
                    with stage("workflow inputs"):
                        attached = admitted.placement.endpoint if admitted.placement.kind == 'attached' else None
                        if attached:
                            from astrid.core.generation.targets import normalize_target
                            attached = normalize_target({"endpoint": attached}).endpoint
                        description, values = resolve_workflow_inputs(
                            frozen, inputs or {}, mode=mode, **({'comfy_url': attached} if attached else {}))
                except ImportError as exc:
                    from astrid.core.generation.preflight import generation_error
                    raise generation_error(exc, code='missing_dependency',
                        details={'field': 'workflow', 'module': exc.name}) from exc
                except (ValueError, RuntimeError, OSError) as exc:
                    raise GenerationInputError(str(exc)) from exc
                workflow_entry = {'id': description['id'], 'kind': description['kind'],
                    'modes': [description['mode']], 'bundle': str(frozen),
                    'binds': {}, 'defaults': {}, 'needs': [], 'consent_source_path': str(original)}
                return self._generate_on_target(registry=_load_model_registry(
                    project_root=project_root, extra_pack_roots=extra_pack_roots), model=None,
                    mode=description['mode'], modality=description['kind'], placement=placement,
                    execution=None, inputs=values, dry_run=dry_run, workflow_entry=workflow_entry,
                    retained_source=retained_source, _admitted=admitted,
                    client=client, project=project, out=out, wait=wait,
                    project_root=project_root, extra_pack_roots=extra_pack_roots,
                    banodoco_config=banodoco_config, active_theme=active_theme,
                    include_missing_roots=include_missing_roots, brief=brief,
                    idempotency_context=idempotency_context, idempotency_key=idempotency_key,
                    recovery_path=recovery_path, resume=resume, read_managed_outputs=read_managed_outputs,
                    timeout_seconds=timeout_seconds, poll_seconds=poll_seconds,
                    check_binaries=check_binaries, python_exec=python_exec,
                    verbose=verbose, argv=argv, **controls)
        _refuse_unbindable_engine(engine, site='a workflow with no explicit target')
        if inputs is not None:
            raise GenerationInputError('workflow inputs require an explicit target')
        if placement_policy is not None:
            from .invocation import _refuse_per_call_lease

            _refuse_per_call_lease(placement_policy, execution_request)
        from astrid.core.generation.availability import require_bundled_workflow_available  # noqa: E405
        for member in (workflow, python):
            if isinstance(member, (str, Path)):
                require_bundled_workflow_available(member)
        inputs = {
            name: value for name, value in {
                "workflow": workflow, "python": python, "companion": companion,
                "source": source, "source_video": source_video,
                "source_video_node": source_video_node,
                "source_video_widget": source_video_widget,
                "managed_assets": managed_assets, "entry_inputs": entry_inputs, "workflow_inputs": workflow_inputs,
                "after_outputs_job": after_outputs_job,
                "comfy_url": comfy_url, "comfy_output_dir": comfy_output_dir,
                "placement_policy": (json.dumps(dict(placement_policy), sort_keys=True, separators=(',', ':'), allow_nan=False)
                                  if placement_policy is not None else None),
                "generation_intent": generation_intent,
            }.items() if value is not None
        }
        invoke_out, invoke_project = _resolve_invoke_project(
            client=client, out=out, project=project, project_root=project_root, dry_run=dry_run,
        )
        if not dry_run and placement_policy and (placement_policy.get("paid") or "approval_ref" in placement_policy):
            from .invocation import _paid_machine_key

            idempotency_key = _paid_machine_key(
                placement_policy, project=invoke_project,
                inputs={k: v for k, v in inputs.items() if k != "generation_intent"},
                metadata=(generation_intent or {}).get("metadata", {}),
                authority=idempotency_context, idempotency_key=idempotency_key)
        sdk_module = importlib.import_module(self.sdk_module_name)
        invoke_result = client.invoke_result if client is not None else sdk_module.invoke_result
        return invoke_result(
            "vibecomfy.run", kind="executor", inputs=inputs, client=client,
            out=invoke_out, project=invoke_project, execution_request=execution_request,
            idempotency_context=idempotency_context, idempotency_key=idempotency_key,
            **({'variant_context': variant_context} if variant_context is not None else {}),
            recovery_path=recovery_path, resume=resume, wait=wait,
            read_managed_outputs=read_managed_outputs, timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds, project_root=project_root,
            extra_pack_roots=extra_pack_roots, banodoco_config=banodoco_config,
            active_theme=active_theme, include_missing_roots=include_missing_roots,
            brief=brief, dry_run=dry_run, check_binaries=check_binaries,
            python_exec=python_exec, verbose=verbose, argv=argv,
        )

    @_generation_boundary
    def script(
        self,
        script: str | Path,
        *,
        project: str | None = None,
        provider: str = "vertex",
        model: str,
        prompt: str = "",
        params: Mapping[str, Any] | None = None,
        max_calls: int = 1,
        placement: str = "machine",
        approval_ref: str | None = None,
        consent: Iterable[str] = (),
        location: str | None = None,
        vertex_project: str | None = None,
        out: Path | str | None = None,
        destination: Mapping[str, Any] | None = None,
        dry_run: bool = False,
        wait: bool = True,
        client: Any | None = None,
        stdin: Any = None,
        project_root: str | Path | None = None,
        extra_pack_roots: tuple[str, ...] = (),
        recovery_path: str | None = None,
    ) -> Any:
        """Run one ad hoc generation script (``-`` reads stdin) under paid, consented admission.

        The script is read once. Its digest drives the independent code consent
        and the paid approval's request digest, and the runner receives a
        private copy of exactly those bytes. Consent and approval are checked
        before any Runtime task exists; ``dry_run`` previews the bindings only.
        """
        from astrid.core.execution.host_errors import HostError
        from astrid.core.execution.machine_host import admit_paid_script_call
        from astrid.core.generation import script as scripting
        from astrid.core.generation.placement import require_script_code_consent

        try:
            spec = scripting.build_script_generation_spec(
                script=script, provider=provider, model=model, prompt=prompt, params=params,
                max_calls=max_calls, placement=placement, location=location,
                vertex_project=vertex_project, approval_ref=approval_ref, consent=consent, stdin=stdin)
        except ValueError as exc:
            raise GenerationInputError(str(exc)) from exc
        snapshot = spec.script_snapshot
        intent = scripting.build_script_generation_intent(spec)
        if dry_run:
            from types import SimpleNamespace

            effect = None
            if isinstance(project, str) and project.strip():
                # A preview opens no Runtime: the capability's publication contract is fixed.
                capability = SimpleNamespace(
                    id=scripting.SCRIPT_CAPABILITY_ID,
                    outputs=(SimpleNamespace(name=scripting.SCRIPT_OUTPUT_PORT, type="file",
                                             artifact_type=f"{spec.modality}/*"),),
                    definition={"metadata": {"generation_publication": {
                        "version": 1, "modality": spec.modality, "output_port": scripting.SCRIPT_OUTPUT_PORT}}})
                effect = build_script_settlement_effect(capability, project=project, spec=spec)
            return {
                "dry_run": True, "capability": scripting.SCRIPT_CAPABILITY_ID,
                "script_sha256": snapshot.script_sha256, "code_consent_token": snapshot.code_consent_token,
                "request_sha256": spec.request_sha256, "provider_binding": spec.provider_binding,
                "provider": spec.provider, "model": spec.model, "destination": spec.destination,
                "location": spec.location, "vertex_project": spec.vertex_project,
                "operation": spec.operation, "estimated_cost_usd_micros": spec.estimated_cost_usd_micros,
                "max_calls": spec.max_calls, "placement": spec.placement,
                "approval_ref": spec.approval_ref, "generation_intent": intent, "settlement_effect": effect,
            }

        try:
            require_script_code_consent(spec.consent, snapshot.script_sha256)
        except ValueError as exc:
            raise GenerationInputError(str(exc), fixes=[{'scope': 'read_only', 'details': {
                'who': 'human',
                'action': (f'Read the script, then re-run with --consent {snapshot.code_consent_token} '
                           '(consent to exactly these bytes; it is separate from the paid approval).'),
            }}]) from exc
        project = project.strip() if isinstance(project, str) else project
        if not project:
            from astrid.sdk.invocation import _runtime_selected_project

            project = _runtime_selected_project(client)
        if not project:
            raise GenerationInputError(
                "a script run publishes into a project; pass project",
                fixes=[{'scope': 'read_only', 'details': {
                    'who': 'agent', 'action': 'Re-run with --project <project> (see `astrid projects list`).'}}])
        if not spec.approval_ref:
            raise GenerationInputError(
                f"{scripting.SCRIPT_CAPABILITY_ID} requires approved paid execution: pass approval_ref",
                fixes=self._script_approval_fix(spec, project))
        shown = getattr(getattr(client, "projects", None), "show", None)
        if callable(shown):
            # Paid admission and the Runtime task must name the same canonical project, never a slug.
            resolved = shown(project)
            if not resolved.ok:
                raise GenerationInputError(
                    f"project {project!r} could not be resolved: {getattr(resolved.error, 'message', resolved.error)}",
                    fixes=[{'scope': 'read_only', 'details': {
                        'who': 'agent', 'action': 'Re-run with an existing --project (see `astrid projects list`).'}}])
            row = resolved.data
            canonical = (row.get("project_id") or row.get("id")) if isinstance(row, Mapping) else None
            if not isinstance(canonical, str) or not canonical:
                raise GenerationInputError(f"project {project!r} lookup returned no canonical project id")
            project = canonical
        prepared_destination = None
        if destination is not None:
            prepared_destination = _prepare_destination(
                destination, client=client, project=project, modality=spec.modality,
                output_count=1, wait=wait)
        try:
            admit_paid_script_call(
                approval_ref=spec.approval_ref, project_id=project, provider_binding=spec.provider_binding,
                script_sha256=snapshot.script_sha256, provider=spec.provider, model=spec.model,
                destination=spec.destination, vertex_project=spec.vertex_project, location=spec.location,
                operation=spec.operation, estimated_cost_usd_micros=spec.estimated_cost_usd_micros,
                max_calls=spec.max_calls, prompt=spec.prompt, params=spec.params,
                placement=spec.placement, modality=spec.modality, consent=spec.consent)
        except (HostError, ValueError) as exc:
            raise GenerationInputError(str(exc), fixes=self._script_approval_fix(spec, project)) from exc

        result = self._invoke(
            scripting.SCRIPT_CAPABILITY_ID,
            kind="executor",
            **({'variant_context': prepared_destination.variant_context}
               if prepared_destination is not None and prepared_destination.variant_context is not None
               else {}),
            client=client,
            project_root=project_root,
            extra_pack_roots=extra_pack_roots,
            out=out,
            project=project,
            inputs={
                # The immutable source travels with the admitted task; no client-local file exists.
                "script_source": snapshot.source_bytes.decode("utf-8"),
                "script_sha256": snapshot.script_sha256,
                "provider": spec.provider,
                "model": spec.model,
                "vertex_project": spec.vertex_project,
                "prompt": spec.prompt,
                "params_json": json.dumps(dict(spec.params), sort_keys=True, separators=(',', ':')),
                "max_calls": spec.max_calls,
                "placement": spec.placement,
                "location": spec.location,
                "approval_ref": spec.approval_ref,
                "consent": list(spec.consent),
                "project": project,
                "generation_intent": intent,
            },
            **({'wait': False} if not wait else {}),
            **({'recovery_path': recovery_path} if recovery_path is not None else {}),
        )
        if not wait:
            return _apply_destination(result, prepared_destination, client=client)
        return _apply_destination(
            _reconstruct_generation_result(result), prepared_destination,
            client=client, task_id=result.kernel_task_id)

    @staticmethod
    def _script_approval_fix(spec: Any, project: str) -> builtins.list[dict[str, Any]]:
        return [{'scope': 'read_only', 'details': {
            'who': 'human',
            'action': ('Have the operator approve this exact call as '
                       f'{_PAID_APPROVAL_DOC} describes, binding project, provider_binding and '
                       'request_sha256; Astrid never auto-approves a paid call.'),
            'project': project, 'provider_binding': spec.provider_binding,
            'request_sha256': spec.request_sha256, 'operator_doc': _PAID_APPROVAL_DOC,
        }}]

    def _generate_on_target(self, **kwargs: Any) -> Any:
        """Run target generation and remove its controller job directories on exit."""
        import shutil

        job_dirs: list[Path] = []
        state = _WorkflowAdmissionState()
        try:
            # ``dry_run`` and ``placement`` are optional for direct callers (for
            # example the pack handle tests), so read them with ``.get`` and admit
            # a placement only when one was actually supplied.
            admitted = kwargs.get("_admitted")
            if admitted is None and not kwargs.get("dry_run", False) and kwargs.get("placement") is not None:
                admitted = kwargs["_admitted"] = _admit_generation_placement(
                    kwargs["placement"], dry_run=kwargs.get("dry_run", False), client=kwargs.get("client"),
                    project_root=kwargs.get("project_root"), extra_pack_roots=kwargs.get("extra_pack_roots", ()))
            if kwargs.get("model") is not None:
                discovery = kwargs.get("_discovery")
                row = (timed_call('entry lookup', discovery.find_entry, kwargs['model'])
                       if discovery is not None else kwargs['model'])
                if row is not None:
                    kwargs.update(_admit_workflow_inputs(
                        row, kwargs.get("inputs") or {}, kwargs, job_dirs, state))
            else:
                kwargs["_admission_state"] = state
            if not kwargs.get("dry_run", False) and admitted is not None and admitted.contribution is not None:
                # The local preflight and the live call share placement, selected entry and engine.
                kwargs["_preview"] = self._generate_on_target_impl(
                    _job_dirs=job_dirs, **{**kwargs, "dry_run": True})
            return self._generate_on_target_impl(_job_dirs=job_dirs, **kwargs)
        finally:
            for directory in job_dirs:
                shutil.rmtree(directory, ignore_errors=True)

    def _generate_on_target_impl(
        self,
        *,
        _job_dirs: builtins.list[Path],
        registry: Any,
        model: str | None,
        mode: str,
        modality: str,
        placement: str | Mapping[str, Any] | Placement | None,
        execution: str | None,
        inputs: dict[str, Any],
        dry_run: bool,
        workflow_entry: dict[str, Any] | None = None,
        retained_source: dict[str, Any] | None = None,
        _admission_state: _WorkflowAdmissionState | None = None,
        _admitted: Any = None,
        _preview: Mapping[str, Any] | None = None,
        _discovery: Any = None,
        _destination: _PreparedDestination | None = None,
        destination: Mapping[str, Any] | None = None,
        _selection: Mapping[str, Any] | None = None,
        **controls: Any,
    ) -> Any:
        """Bind a catalog template and admit it through the workflow facade.

        Qualify candidates before placement discovery. An attached server can
        be used without installing or owning a managed ComfyUI.
        """
        import json
        from tempfile import TemporaryDirectory

        from astrid.core.contracts.errors import AstridError
        from astrid.core.generation import placement as placements
        from astrid.core.generation.backends.vibecomfy import VibeComfyBackend
        from astrid.core.generation.job_inputs import trusted_temp_path
        from astrid.core.generation.preflight import (
            GenerationReadinessError,
            compare_versions,
            generation_error,
            readiness_envelope,
            require_generation_target_readiness,
            select_generation_target,
        )
        from astrid.packs.generation.extensions.points.machine_protocol import MAX_LIFETIME_S

        requested_align = controls.pop('align', None)  # None: not asked for; RunPod then aligns, local checks
        align = _align_mode(requested_align or 'check')
        requested_engine = controls.pop('engine', None)  # canonical and admitted by _generation_controls
        if requested_engine is not None:
            from astrid.core.generation.targets import canonical_engine
            requested_engine = canonical_engine(requested_engine)
            if _preview is not None and _preview["target"]["engine"] != requested_engine:
                raise GenerationInputError("the selected generation engine changed after preview")

        if execution not in {None, "local"}:
            raise CapabilityValidationError(
                "placement selects a local ComfyUI workflow; use execution='local'"
            )
        # This route submits one canonical workflow. Count belongs to the
        # executor loop on the older typed action and must not be ignored here.
        if inputs.get("count", 1) != 1:
            raise CapabilityValidationError(
                "generate with target currently requires count=1"
            )
        if inputs.get("shot_generation_recipe") is not None:
            raise CapabilityValidationError(
                "shot_generation_recipe requires the generation image action"
            )
        if destination is not None and _destination is None:
            # Plan 37: parse, resolve and preflight the whole destination before
            # any task is admitted, exactly as the one ``generate`` does.
            _, destination_project = _resolve_invoke_project(
                client=controls.get('client'), out=controls.get('out'),
                project=controls.get('project'), project_root=controls.get('project_root'),
                dry_run=dry_run)
            _destination = _prepare_destination(
                destination, client=controls.get('client'), project=destination_project,
                modality=modality, output_count=_destination_output_count(inputs),
                wait=controls.get('wait', True))
            controls['project'] = destination_project
        # Catalog priority is explicit, stable and per modality/mode. Unknown
        # catalog entries and user entries remain eligible in lexical order.
        from astrid.core.generation import defaults as generation_defaults
        from astrid.core.generation import entries as workflow_entries
        from astrid.core.generation import settings as generation_settings
        from astrid.core.generation.workflows import BuildTransport, build_transport
        from astrid.packs.vibecomfy.asset_manifest import require_asset_placement
        from astrid.packs.vibecomfy.production_engine import ProductionEngineError
        discovery = _discovery
        if discovery is None:
            scoped = controls.get('project_root') is not None or controls.get('extra_pack_roots')
            discovery = workflow_entries._EntryDiscovery(load_registry=None if scoped else lambda: registry)
        settings_snapshot = generation_settings.read(controls.get('client'))
        automatic = model is None and workflow_entry is None
        pinned_owner, preferred = generation_defaults.dispatch_ids(
            modality, mode, settings_snapshot, discovery=discovery, automatic=automatic,
        )
        pinned = pinned_owner[1] if pinned_owner is not None else None
        preferred_ids = tuple(entry for _, entry in preferred)

        def owned(candidate: Any, pack: str | None) -> bool:
            """Whether the candidate is the one the qualified owner ``pack`` names.

            A catalog, saved or ready entry has no contributing pack, and ``vibecomfy`` is the
            label a pin gives any workflow row; both match. A contributed row matches only its pack,
            so a second pack that offers the same short id is never taken for the pinned owner.
            """
            if pack is None or candidate[0] == "catalog":
                return True
            owner = workflow_entries.entry_owner(candidate[1])
            return owner is None or owner == pack or pack == 'vibecomfy'

        def rank(candidate: Any) -> tuple[int, str]:
            identifier = candidate[1].id if candidate[0] == "catalog" else candidate[1]["id"]
            position = next((index for index, (pack, entry) in enumerate(preferred)
                             if entry == identifier and owned(candidate, pack)), len(preferred))
            return (position, identifier)

        candidates: builtins.list[tuple[str, Any]]
        if workflow_entry is not None:
            candidates = [("workflow", workflow_entry)]
        elif model is not None:
            manifest = timed_call("entry lookup", discovery.find_entry, model)
            if manifest is not None:
                candidates = [("workflow", manifest)]
            else:
                try:
                    candidates = [("catalog", registry.get(model))]
                except KeyError as exc:
                    raise CapabilityValidationError(str(exc)) from exc
        else:
            candidates = [("catalog", entry) for entry in registry.list_by_modality(modality)
                          if (entry.id not in _EXPLICIT_ONLY_ENTRIES or entry.id in preferred_ids)
                          and mode in entry.modes and _local_template(entry, mode)]
            candidates += [("workflow", entry) for entry in
                           [*({**entry, 'source': 'user-entry'} for entry in timed_call("pack discovery", discovery.users)),
                            *timed_call("entry discovery", discovery.ready_candidates)]
                           if entry["kind"] == modality and mode in entry["modes"]
                           and (entry["id"] not in _EXPLICIT_ONLY_ENTRIES or entry["id"] in preferred_ids)
                           and (not entry.get("registry_id") or entry["id"] in preferred_ids)]
            if pinned is not None and not any(
                    (c[1].id if c[0] == "catalog" else c[1]["id"]) == pinned and owned(c, pinned_owner[0])
                    for c in candidates):
                qualify = () if pinned_owner[0] is None else (pinned_owner[0],)
                found = timed_call("entry lookup", discovery.find_entry, pinned, *qualify)
                if found is None and qualify:
                    # A pin's pack that labels no contribution (a saved or ready entry) is found by id.
                    found = timed_call("entry lookup", discovery.find_entry, pinned)
                if found is not None:
                    candidates.append(("workflow", found))
            candidates.sort(key=rank)
        from astrid.core.generation.availability import (
            require_entry_available,
            require_model_available,
        )
        with stage("candidate qualification"):
            qualified = []
            filtered = []
            for source, candidate in candidates:
                identifier = candidate.id if source == 'catalog' else candidate['id']
                try:
                    if source == 'catalog':
                        if automatic:
                            require_model_available(identifier, mode, 'local')
                        else:
                            _validate_catalog_target_request(registry=registry, candidate=candidate,
                                mode=mode, modality=modality, inputs=inputs)
                    else:
                        if not automatic and (candidate['kind'] != modality or mode not in candidate['modes']):
                            raise CapabilityValidationError(f"entry {identifier!r} does not support {modality}/{mode}")
                        require_entry_available(candidate, mode)
                except AstridError as exc:
                    if not automatic or exc.code != 'generation_route_unqualified':
                        raise
                    filtered.append((identifier, exc))
                    continue
                qualified.append((source, candidate))
        if automatic and filtered and not qualified:
            raise AstridError(
                'No qualified generation candidate remains; filtered routes: '
                + '; '.join(f'{identifier}: {exc}' for identifier, exc in filtered),
                code='generation_route_unqualified', recovery_command=filtered[0][1].fix)
        candidates = qualified
        if requested_engine is not None and candidates:
            # Only entries the chosen engine implements remain; refuse before any provisioning.
            compatible = [(source, candidate) for source, candidate in candidates
                          if ((candidate.get('engine') if source == 'workflow' else None) or 'comfyui')
                          == requested_engine]
            if not compatible:
                identifier = candidates[0][1].id if candidates[0][0] == 'catalog' else candidates[0][1]['id']
                raise GenerationInputError(
                    f"entry {identifier!r} has no {requested_engine!r} implementation; nothing was provisioned")
            candidates = compatible
        if candidates and candidates[0][0] == 'workflow':
            discovery.complete_ready(candidates[0][1])
        default_id = (candidates[0][1].id if candidates[0][0] == 'catalog'
                      else candidates[0][1]['id']) if candidates else None
        admitted = _admitted or _admit_generation_placement(
            placement, dry_run=dry_run, client=controls.get("client"), project_root=controls.get("project_root"),
            extra_pack_roots=controls.get("extra_pack_roots", ()))
        placement = admitted.placement
        is_managed_target = placement.kind == 'local'
        is_remote_target = admitted.contribution is not None
        # A sealed single-call worker runs one pinned image; prepare against the inventory that
        # image can admit, never the host's ambient packs (see ``sealed_worker_pack_registry``).
        worker_pack_registry = sealed_worker_pack_registry(admitted)
        if is_remote_target and not dry_run and _preview is None:
            raise GenerationInputError("remote generation requires an admitted preview")
        if admitted.runpod and not dry_run:
            try:
                _require_claimed_machine(placement.kind, placement.machine)
            except GenerationInputError:
                # Keep local entry admission ahead of the missing-machine
                # refusal, just as the owning host does before attaching a job.
                entry_id = workflow_entry.get('id') if workflow_entry is not None else model
                if entry_id is not None:
                    machine = admitted.registry.entry(admitted.contribution)
                    entry_refusal = getattr(machine, 'entry_refusal', None)
                    reason = entry_refusal(entry_id) if callable(entry_refusal) else None
                    if reason is not None:
                        raise GenerationInputError(reason) from None
                raise
        code_consent = tuple(controls.get('consent', ()))
        placement_policy = None
        if is_managed_target:
            placement_policy = {"kind": "local", "device": placement.device}
            if placement.policy.requested_idle_timeout_s is not None:
                placement_policy["idle_timeout_s"] = placement.policy.requested_idle_timeout_s
        if _preview is not None:
            placement_policy = _machine_policy(admitted, engine=_preview["target"]["engine"], consent=code_consent)
            candidates = [(source, candidate) for source, candidate in candidates
                          if (candidate.id if source == "catalog" else candidate["id"]) == _preview["entry"]["id"]]
            if not candidates:
                raise GenerationInputError("the selected generation entry changed after preview")
        remote_engine = pending_target = None
        for name in ('engine', 'consent'):
            controls.pop(name, None)
        # Managed and remote workflows are frozen from declarations. The host
        # validates that exact selection after alignment and engine readiness.
        target_client = (None if is_remote_target else timed_call("target check", select_generation_target,
            placements.comfy_selector(placement), repo=controls.get("project_root"),
            entry_id=model or (workflow_entry or {}).get('registry_id') or (workflow_entry or {}).get('id') or default_id,
            mode=mode, defer_managed=is_managed_target))
        backend = VibeComfyBackend(target_client=target_client)

        # A standalone paid preview exposes the exact request digest to the
        # approving host. The internal preview of an approved call needs only
        # the ordinary readiness checks.
        quote = (dry_run and not admitted.approval_ref and admitted.identity.get("paid")
                 and admitted.identity.get("lifecycle") == "per_call")
        pending = _PendingMachineInputs(_job_dirs) if quote or (admitted.approval_ref and not dry_run) else None
        if admitted.approval_ref and not dry_run:
            controls["out"], controls["project"] = _resolve_invoke_project(
                client=controls.get("client"), out=controls.get("out"), project=controls.get("project"),
                project_root=controls.get("project_root"), dry_run=True)
            show = getattr(getattr(controls.get("client"), "projects", None), "show", None)
            if controls["project"] and callable(show):
                resolved = show(controls["project"])
                row = resolved.data if resolved.ok else None
                project_id = row.get("project_id") if isinstance(row, Mapping) else getattr(row, "project_id", None)
                if not isinstance(project_id, str) or not project_id:
                    raise GenerationInputError("paid execution requires a canonical Runtime project")
                controls["project"] = project_id

        def import_member(path: Path) -> dict[str, Any]:
            if pending is not None:
                return pending.stage(path)
            return _import_generation_member(path, candidate_controls)

        source_ref = retained_source

        def retain_source(filename: str, data: bytes) -> None:
            nonlocal source_ref
            with stage("source retention"):
                with TemporaryDirectory(prefix='astrid-generation-source-') as scratch:
                    snapshot = Path(scratch) / filename
                    snapshot.write_bytes(data)
                    source_ref = import_member(snapshot)

        selected = None
        failures: list[str] = []
        state = _admission_state or _WorkflowAdmissionState()
        variant_context = _destination.variant_context if _destination is not None else None
        for source, candidate in candidates:
            with stage("candidate preparation"):
                if source == 'workflow':
                    candidate = discovery.complete_ready(candidate)
                source_ref = retained_source
                identifier = candidate.id if source == "catalog" else candidate["id"]
                set_stage_detail(identifier)
                inspect_candidate = model is None and source == "workflow" and candidate.get("inspect_inputs_declared")
                admission = None
                if inspect_candidate:
                    admission_key = (identifier, candidate["contribution"], candidate.get("pack_root", ""))
                    admission = state.entries.get(admission_key)
                if (admission is None and automatic and identifier != pinned and source == "workflow"
                        and candidate.get('hooks_declared')):
                    # A contributed default may require a different public input shape. Only
                    # skip it for missing required inputs; a chosen candidate's build errors
                    # and explicitly pinned entries remain fail-closed.
                    description = discovery.describe_entry(identifier, mode=mode, _native=True)
                    names = {name for port in description['inputs']
                             for name in (port['name'], *port.get('aliases', []))}
                    try:
                        workflow_entries.validate_inputs(description, {k: v for k, v in inputs.items() if k in names})
                    except workflow_entries.MissingRequiredEntryInputsError as exc:
                        failures.append(f"{identifier}: {exc}")
                        continue
                candidate_inputs = inputs
                candidate_controls = dict(controls)
                if inspect_candidate:
                    # The remote dry and live passes share inputs and custody from
                    # the same selected contribution's controller admission.
                    if admission is None:
                        try:
                            validated = _validate_workflow_build_inputs(candidate, inputs)
                        except ValueError as exc:
                            raise generation_error(
                                exc, entry={'id': identifier, 'engine': 'comfyui', 'mode': mode},
                                code="input_rejected") from exc
                        admission = {"inputs": validated,
                                     **_admit_workflow_inputs(candidate, validated, controls, _job_dirs, state)}
                        state.entries[admission_key] = admission
                    candidate_inputs = admission["inputs"]
                    candidate_controls.update({key: value for key, value in admission.items() if key != "inputs"})
                try:
                    assets = {}
                    approved_files = None
                    transport = BuildTransport()
                    if is_remote_target:
                        template = (None if source == "workflow" else _local_template(candidate, mode))
                        if source == "workflow" and candidate.get('hooks_declared'):
                            import tempfile

                            _job_dirs.append(trusted_temp_path(Path(tempfile.mkdtemp(prefix='astrid-job-'))))
                            candidate = workflow_entries.attach_hooks(candidate, candidate_inputs, _job_dirs[-1],
                                                                    registry=worker_pack_registry)
                        if _preview is not None:
                            remote_engine = _preview["target"]["engine"]
                        elif requested_engine is not None:
                            remote_engine = requested_engine
                        elif admitted.runpod:
                            # A local workflow declaration runs on the local engine; the auto-selected
                            # discovery row carries no ``engine`` key, so default it here rather than
                            # refuse once a second RunPod recipe exists.
                            runpod_entry = ({**candidate, 'engine': candidate.get('engine') or workflow_entries.WORKFLOW_ENGINE}
                                            if source == "workflow" else
                                            (discovery.find_entry(template) if template else None))
                            remote_engine = workflow_entries.runpod_engine(runpod_entry)
                        else:
                            # This facade currently prepares only ComfyUI workflows.
                            remote_engine = "comfyui"
                        if getattr(placement, "engine", None) not in (None, remote_engine):
                            raise GenerationInputError(f"{placement.kind} does not support engine {placement.engine!r}")
                        pending_target = {"engine": remote_engine, "placement": placement.kind,
                                          "state": "pending_host_readiness", **admitted.identity}
                    if source == "catalog":
                        if is_managed_target and not dry_run:
                            timed_call("target check", require_generation_target_readiness, candidate, mode, target_client)
                        workflow, plan, schema, assets = timed_call("workflow build", _prepare_catalog_target_workflow,
                            registry=registry, candidate=candidate, mode=mode, modality=modality,
                            inputs=inputs, target_client=target_client, backend=backend,
                            retain_source=retain_source if not dry_run or quote else None,
                            defer_target=is_remote_target or (is_managed_target and not dry_run), align=align,
                            reuse_default_registry=getattr(
                                registry, '_astrid_default_generation_registry', False))
                    else:
                        from types import SimpleNamespace
                        prerequisite = SimpleNamespace(id=identifier, modes={mode: SimpleNamespace(
                            backends={"local": SimpleNamespace(template=str(candidate["bundle"]))})})
                        initial_readiness = None
                        if not is_remote_target:
                            try:
                                timed_call("target check", require_generation_target_readiness, prerequisite, mode, target_client)
                            except GenerationReadinessError as exc:
                                if not (is_managed_target and target_client is None
                                        and exc.code == 'engine_not_found'
                                        and not candidate.get('hooks_declared')
                                        and (workflow_entry is not None or candidate.get('source') == 'user-entry')):
                                    raise
                                # Imported workflows can still be inspected offline.
                                # Keep the engine refusal and collect missing pack
                                # evidence from the same graph before returning it.
                                initial_readiness = exc.readiness
                        if candidate["kind"] != modality or mode not in candidate["modes"]:
                            raise ValueError(f"entry {identifier!r} does not support {modality}/{mode}")
                        # The selected workflow owns preparation. Its catalog association
                        # supplies discovery/qualification metadata, not another selector.
                        if candidate.get('hooks_declared') and 'build' in workflow_entries.entry_hooks(candidate):
                            # A contribution with a build hook owns its graph: build (CPU, deterministic) picks it
                            # from the request; after_outputs shares this job directory. Plan 32 T6b-3.
                            if controls.get('wait') is False and not dry_run and not is_remote_target:
                                # after_outputs reads the build state in this call's job directory, which is
                                # removed when the call returns; a queued task would find it gone.
                                raise CapabilityValidationError(
                                    f"entry {identifier!r} runs a post-generation step on this machine; "
                                    "it cannot run with --no-wait (the build state lives only for this call)")
                            import tempfile

                            job_dir = candidate.get('job_dir')
                            if not job_dir:
                                job_dir = trusted_temp_path(Path(tempfile.mkdtemp(prefix='astrid-job-')))
                                _job_dirs.append(Path(job_dir))
                            # Discovery checks only required ports. The selected hook must
                            # honor the same declared-controls contract as an explicit entry.
                            build_inputs = _validate_workflow_build_inputs(candidate, candidate_inputs)
                            build_options: dict[str, Any] = {}
                            published_sources: list[dict[str, Any]] = []
                            if (not dry_run or quote) and workflow_entries.publishes_source(candidate):
                                def publish_source(path: Path, expected: str) -> tuple[Path, dict[str, Any]]:
                                    descriptor = import_member(path)
                                    if descriptor['sha256'] != expected:
                                        raise CapabilityInvocationError('managed source digest mismatch during publication')
                                    if pending is not None:
                                        published_sources.append(dict(descriptor))
                                        return pending.path(descriptor), descriptor
                                    client = candidate_controls.get('client')
                                    project = candidate_controls.get('project')
                                    opened = client.media.open(project, descriptor['digest'], materialize=True,
                                        cache_root=Path(job_dir) / 'published-source', preview_bytes=0,
                                        max_bytes=max(descriptor['bytes'], 1))
                                    if not opened.ok:
                                        raise CapabilityInvocationError(
                                            f"could not reopen managed source: {opened.error.message}")
                                    published_sources.append(dict(descriptor))
                                    return Path(opened.data['local_path']), descriptor
                                build_options['publish_source'] = publish_source
                            built = timed_call('workflow build', workflow_entries.build_entry,
                                candidate, build_inputs, job_dir, check_runtime=not dry_run and not is_remote_target,
                                registry=worker_pack_registry, **build_options)
                            transport = build_transport(built)
                            require_asset_placement(placement.kind, (transport.lineage or {}).values())
                            if transport.build_commitment is not None:
                                from astrid.core.execution.build_commitment import (
                                    freeze_proposal_authority,
                                )
                                from astrid.core.execution.host_errors import HostError
                                try:
                                    candidate_controls['idempotency_context'] = freeze_proposal_authority(
                                        candidate_controls.get('idempotency_context'), transport.build_commitment)
                                except HostError as exc:
                                    raise CapabilityValidationError(str(exc)) from exc
                            if transport.remote is not None:
                                descriptor = dict(transport.remote.descriptor)
                                published = next((source for source in published_sources if source == descriptor), None)
                                if published is None:
                                    raise CapabilityInvocationError(
                                        "remote workflow source descriptor must match a source published by this build")
                                transport = replace(transport, remote=replace(transport.remote, descriptor=published))
                            workflow, assets = built['workflow'], dict(built.get('assets') or {})
                            plan = {'kind': candidate['kind'], 'unbound': [], 'bindings': dict(built['bindings']),
                                    'build_plan': built.get('plan'), 'job_dir': str(job_dir)}
                            if (not dry_run or quote) and source_ref is None:
                                retained = Path(built['bundle']) / 'source.json'
                                retain_source(retained.name, retained.read_bytes())
                            schema = timed_call('target node list', workflow_entries.target_schema,candidate, workflow, target_client, engine=remote_engine,
                                pending_target=pending_target,
                                align=(requested_align or 'align') if is_remote_target else align)
                        else:
                            with _snapshot_generation_workflow(workflow_entries.bundle_path(candidate)) as frozen:
                                if initial_readiness is None and (not dry_run or quote) and source_ref is None:
                                    original_path = frozen
                                    retained = frozen.with_name('source.json')
                                    if retained.is_file():
                                        original_path = retained
                                    retain_source(original_path.name, original_path.read_bytes())
                                workflow, plan, assets = timed_call("workflow build", workflow_entries.prepare,
                                    frozen, target_client=target_client, mode=mode,
                                    binds=candidate.get("binds"), defaults=candidate.get("defaults"), values=candidate_inputs)
                            if plan["kind"] != modality:
                                raise ValueError("entry kind does not match workflow output")
                            if plan["unbound"]:
                                raise ValueError("workflow has no binding for requested controls: " + ", ".join(plan["unbound"]))
                            if workflow_entry is not None:
                                from vibecomfy.entries import draft_entry
                                needs = timed_call('entry needs', draft_entry, workflow, identifier)['needs']
                                # A raw audio workflow may run without being saved
                                # as one of the catalog's named audio modes.
                                needs.extend(need for need in candidate.get('needs', [])
                                             if need.get('ambiguity') and need not in needs)
                                candidate = {**candidate, 'needs': _explicit_workflow_needs(needs)}
                            schema = timed_call('target node list', workflow_entries.target_schema,candidate, workflow, target_client, engine=remote_engine,
                                pending_target=pending_target,
                                align=(requested_align or 'align') if is_remote_target else align,
                                **({'initial_readiness': initial_readiness} if initial_readiness is not None else {}))
                    from vibecomfy.workflow_bundle import load_bundle
                    if source == "workflow":
                        # Re-emit the edited canonical workflow before approval so
                        # the input bindings are represented by a fresh revision.
                        from vibecomfy.workflow_bundle import emit_bundle
                        with TemporaryDirectory(prefix="astrid-entry-approval-") as scratch:
                            bundle = timed_call("workflow emission", emit_bundle, workflow, Path(scratch) / "workflow.py", {"operation": "authored"})
                            bundle.require_canonical_authority("generate on target")
                            approval = timed_call("approval compile", bundle.compile, schema_provider=schema) if schema is not None and not assets else None
                            approved_files = (Path(scratch, "workflow.py").read_bytes(),
                                              Path(scratch, "workflow.vibe.json").read_bytes())
                    else:
                        bundle = timed_call("approval compile", load_bundle, workflow)
                        bundle.require_canonical_authority("generate on target")
                        approval = timed_call("approval compile", bundle.compile, schema_provider=schema) if schema is not None and not assets else None
                except (AstridError, ValueError, KeyError, OSError, CapabilityValidationError, ProductionEngineError) as exc:
                    if (model is not None or workflow_entry is not None or identifier in preferred_ids
                            or getattr(exc, "code", None) in {"COMFY_TARGET_NOT_READY", "engine_not_found"}):
                        # A preferred default owns its failure. Never silently
                        # replace it with another model after preparation fails.
                        if isinstance(exc, AstridError):
                            raise generation_error(exc) from exc
                        if isinstance(exc, CapabilityValidationError):
                            raise
                        if align == 'check' and 'not present locally' in str(exc):
                            if target_client is not None and target_client.target.kind == 'attached':
                                remedy = 'put the missing model files in their folders on your ComfyUI, then retry'
                            else:
                                remedy = (f"run: astrid generate align --apply --consent user_env"
                                          f" --entry {identifier}")
                            exc = ValueError(
                                f"{exc}. Fix: pass --align trust to accept the workflow's declared models as present "
                                f"on the target (unverified), or {remedy}")
                        raise generation_error(exc, entry={'id': identifier, 'engine': 'comfyui', 'mode': mode},
                            target=getattr(target_client, 'generation_target', None),
                            code='missing_dependency' if 'missing' in str(exc).lower() else 'input_rejected') from exc
                    failures.append(f"{identifier}: {exc}")
                    continue
                inputs = candidate_inputs
                controls = candidate_controls
                selected = (identifier, workflow, bundle, plan, schema, approval, assets, approved_files)
                break
        if selected is None:
            raise AstridError(
                f"No ready local {modality} model supports mode {mode!r} on the selected target"
                + (": " + "; ".join(failures) if failures else ""),
                code="COMFY_TARGET_NO_MODEL", field="model",
                fix="Use an attached ComfyUI with the required nodes and models, or an installed managed runtime",
            )
        entry_id, workflow, bundle, plan, schema, approval, assets, approved_files = selected
        from astrid.core.generation.node_approvals import authorize_nodes
        node_manifest = workflow_entries.engine_table()['comfyui'].workflow_requirements([workflow])
        from astrid.core.generation.consent import current_consent_command
        retry = ['astrid', 'generate', *(current_consent_command() or controls.get('argv', ()))]
        if len(retry) == 2:
            retry += (['workflow', candidate['consent_source_path']] if source == 'workflow'
                      and candidate.get('consent_source_path') else [modality, '--entry', entry_id])
            retry += ['--mode', mode, '--placement', 'managed' if placement.kind == 'local'
                      else placement.endpoint if placement.kind == 'attached' else placement.kind]
            for name, value in inputs.items():
                retry.extend(['--input', name + '=' + (value if isinstance(value, str) else json.dumps(value))])
        if dry_run and '--dry-run' not in retry:
            # The caller asked for a preview: the replayed invocation must stay
            # one, so following this retry can never submit a live paid call.
            retry.append('--dry-run')
        if is_remote_target and node_manifest['extra']['nodes']:
            from vibecomfy.node_approvals import PLACEMENT_CLASSES
            if placement.kind not in PLACEMENT_CLASSES:
                raise GenerationInputError(f"node code approval is unavailable for placement {placement.kind!r}")
        code_approvals = authorize_nodes(node_manifest['extra']['nodes'],
            placement_class=placement.kind, consent=code_consent,
            entry=candidate if source == 'workflow' else None,
            retry_argv=retry, persist=not dry_run, workflow=workflow)
        target_record = getattr(target_client, 'generation_target', None)
        from astrid.core.generation.targets import TargetRecord
        if target_record is None:
            target_record = TargetRecord(owner='human' if target_client else 'astrid',
                endpoint=target_client.target.url if target_client else None)
        # Recorded versions are provenance; only known differences warn.
        requirements = getattr(workflow, 'requirements', None)
        recorded = getattr(workflow, 'recorded_versions', None) or {}
        runtime = getattr(requirements, 'runtime', None)
        if not recorded and runtime is not None:
            recorded = {'comfyui': runtime.comfy_version, 'python': runtime.python_version}
        observed = {**(target_record.facts.get('versions') or {})}
        system = target_record.facts.get('system') or {}
        observed.setdefault('comfyui', system.get('comfyui_version'))
        observed.setdefault('python', system.get('python_version'))
        if not isinstance(recorded, dict):
            recorded = {}
        inventory_entry = candidate if source == 'workflow' else {'binds': {}, 'defaults': {}}
        inventory = workflow_entries.input_inventory(workflow_entries._workflow_inputs(
            inventory_entry, mode, workflow=workflow))
        effective_values = {row['name']: workflow.inputs[row['name']].value for row in inventory
                            if row['name'] in workflow.inputs}
        effective_values.update((plan or {}).get('bindings', inputs))
        description = {'id': entry_id, 'engine': 'comfyui', 'mode': mode, 'kind': modality,
                       'inputs': inventory,
                       'effective_values': effective_values,
                       'accepted_inputs': sorted(inputs), 'rejected_inputs': []}
        if source == 'workflow' and candidate.get('license_notice'):
            description['license_notice'] = candidate['license_notice']
        readiness = readiness_envelope(entry=description, target=(
            pending_target if is_remote_target else target_record),
                                      issues=compare_versions(recorded, observed))
        if dry_run:
            # A grouped request resolved a record naming the model it runs, which is not always the
            # entry it was reached by: a native entry's id is an action (Plan 17 R1.9). Report that
            # model, and keep the entry id the lookup key everywhere else.
            reported_model = entry_id if _selection is None else str(_selection['model'])
            preview = dict(plan or {"model": reported_model, "mode": mode})
            preview.update(model=reported_model, mode=mode, reason=("explicitly selected workflow entry" if model is not None or workflow_entry is not None else "highest-ranked ready local entry for the requested kind and mode on the selected target"))
            # Name the VibeComfy workflow the selected entry resolved to.
            ready_template = (getattr(workflow, 'metadata', None) or {}).get('ready_template')
            if isinstance(ready_template, str) and ready_template:
                preview.setdefault('workflow', ready_template)
            if approval is not None:
                preview["approval"] = {"status": "approved", "api_digest": approval.api_digest}
            # Only managed placements run declaration preparation on the execution host.
            if is_managed_target or is_remote_target:
                from vibecomfy.workflow_bundle import emit_bundle

                from astrid.core.generation.managed_preparation import judge_declarations
                from astrid.packs.vibecomfy.production_engine import (
                    _canonical_bundle_value,
                    load_workflow_path,
                )
                with TemporaryDirectory(prefix="astrid-dry-declarations-") as scratch:
                    root = Path(scratch)
                    capsule = root / "workflow.py"
                    if approved_files is None:
                        emit_bundle(workflow, capsule, {"operation": "authored"})
                    else:
                        capsule.write_bytes(approved_files[0])
                        capsule.with_suffix(".vibe.json").write_bytes(approved_files[1])
                    loaded = load_workflow_path(capsule, root / "load")
                    canonical = _canonical_bundle_value(loaded.resolved).workflow
                    manifest, _ = judge_declarations(canonical, root / "engine",
                                                     workflow_entries.engine_table()['comfyui'])
                if placement.kind == 'local':
                    from astrid.core.generation.managed_preparation import configured_models_root
                    manifest = {**manifest, 'models_root': configured_models_root()}
                readiness['entry']['requirements'] = manifest
            # Every dry run runs the invocation preflight that precedes a paid submission.
            _offline_invocation_preflight(
                workflow, plan=plan, assets=assets or {},
                comfy_url=(target_client.target.url if placement.kind == 'attached' and target_client is not None else None),
                lineage=transport.lineage, source_video=transport.preflight_source_video,
                approved_files=approved_files)
            readiness['entry'].update(preview)
            if _selection is not None:
                # The tool, owner and implementation this dry run resolved; submission carries the same record.
                readiness['entry']['selection'] = dict(_selection)
            if align == 'trust':
                readiness['alignment'] = {'mode': 'trust', 'verified': False}
            if is_remote_target:
                # A paid quote and an ordinary dry run run the same admitted
                # local validate_policy as submission (no binding or transport),
                # so a readiness never appears validated while its provider
                # policy is unchecked.
                placement_policy = _machine_policy(admitted, engine=remote_engine, consent=code_consent, preview=True)
                if MAX_LIFETIME_S in placement_policy:
                    # The preview names the one bound its submission carries:
                    # a per-call preview and the job it precedes are one
                    # pinned placement, bound alike.
                    readiness["target"][MAX_LIFETIME_S] = placement_policy[MAX_LIFETIME_S]
            if not quote:
                return readiness

        from vibecomfy.workflow_bundle import emit_bundle
        if source_ref is None:
            raise CapabilityInvocationError('generation did not retain its original source')

        with TemporaryDirectory(prefix="astrid-generate-target-") as scratch:
            with stage("bundle materialisation"):
                root = Path(scratch)
                if approved_files is None:
                    timed_call("workflow emission", emit_bundle, workflow, root / "workflow.py", {"operation": "authored"})
                else:
                    (root / "workflow.py").write_bytes(approved_files[0])
                    (root / "workflow.vibe.json").write_bytes(approved_files[1])
                # The native bindings sent as workflow_inputs below.
                sent_inputs = {name: value for name, value in (plan or {}).get('bindings', {}).items()
                               if name not in assets}
                sent_seed = sent_inputs.get('seed')
                asset_arguments: dict[str, Any] = {}
            if assets:
                with stage("bundle materialisation"):
                    import zipfile

                    from astrid.packs.vibecomfy.asset_manifest import build_asset_manifest
                    manifest = build_asset_manifest(assets, lineage=transport.lineage)
                    archive = root / "assets.zip"
                    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
                        if pending is None:
                            zipped.writestr("manifest.json", json.dumps(manifest))
                            for record in manifest["assets"]:
                                zipped.write(assets[record["binding"]], record["member"])
                        else:
                            # Approval covers exact archive bytes, independent of file mtimes.
                            from shutil import copyfileobj

                            zipped.writestr(zipfile.ZipInfo("manifest.json"), json.dumps(manifest))
                            for record in manifest["assets"]:
                                info = zipfile.ZipInfo(record["member"])
                                info.compress_type = zipfile.ZIP_DEFLATED
                                with Path(assets[record["binding"]]).open("rb") as src, zipped.open(
                                        info, "w", force_zip64=True) as dst:
                                    copyfileobj(src, dst)
                    asset_arguments["managed_assets"] = import_member(archive)
            if is_remote_target and entry_id != 'workflow':
                with stage("bundle materialisation"):
                    from astrid.core.generation.job_inputs import write_archive
                    # A requested filename_prefix is bound to the workflow's declared output
                    # (workflow_inputs). The shipped archive carries it only when the entry
                    # declares it as an input; an entry without that port must not refuse it.
                    archive_inputs = {name: value for name, value in inputs.items() if name != 'filename_prefix'}
                    remote = transport.remote
                    if remote is not None:
                        asset_arguments['source_video'] = dict(remote.descriptor)
                        authority = dict(controls.get('idempotency_context') or {})
                        collisions = authority.keys() & remote.idempotency.keys()
                        if collisions:
                            names = ', '.join(sorted(collisions))
                            raise CapabilityValidationError(f"reserved generation lineage keys: {names}")
                        controls['idempotency_context'] = {**authority, **remote.idempotency}
                        archive_inputs = dict(remote.inputs)
                    public, public_values = discovery.resolve_entry_inputs(entry_id, archive_inputs, mode=mode)
                    if 'filename_prefix' in inputs and any(
                            'filename_prefix' in {port['name'], *port.get('aliases', [])} for port in public['inputs']):
                        public, public_values = discovery.resolve_entry_inputs(
                            entry_id, {**archive_inputs, 'filename_prefix': inputs['filename_prefix']}, mode=mode)
                    if 'seed' in {port['name'] for port in public['inputs']} and 'seed' in (plan or {}).get('bindings', {}):
                        public_values['seed'] = plan['bindings']['seed']
                    archive = write_archive(root / 'entry-inputs.zip', public_values, public['inputs'])
                    asset_arguments['entry_inputs'] = import_member(archive)
            hook_job = None
            if source == 'workflow' and not is_remote_target and plan and plan.get('job_dir') and 'after_outputs' in (candidate.get('hooks') or workflow_entries.entry_hooks(candidate)):
                with stage("bundle materialisation"):
                    # The hook runs where the job runs, after the outputs are written and before they are sealed.
                    # On a rented machine the pod-side `astrid generate` rebuilds and runs it from the shipped inputs;
                    # this controller's job directory is not shipped.
                    job = workflow_entries.entry_job(candidate, inputs, plan['job_dir'], hooks={})
                    # The qualified owner rides with the id: two packs may share one short id, and the
                    # hook that runs must be the pinned pack's own.
                    owner = workflow_entries.entry_owner(candidate)
                    hook_job = json.dumps({'entry': candidate['id'], 'job_dir': plan['job_dir'],
                                           'inputs': job['inputs'], 'files': job['files'],
                                           **({'owner': owner} if owner is not None else {})}, sort_keys=True)
            files = {"python": import_member(root / "workflow.py"),
                     "companion": import_member(root / "workflow.vibe.json"),
                     "source": source_ref, **asset_arguments}
            bindings = json.dumps(sent_inputs, sort_keys=True, allow_nan=False)
            metadata = {"model": entry_id, "mode": mode, "code_approvals": code_approvals,
                        **({"align": requested_align} if requested_align is not None else {}),
                        **({"selection": dict(_selection)} if _selection is not None else {})}
            if pending is not None:
                from .invocation import _paid_machine_key, _paid_machine_request

                if quote:
                    # The quote is the one dry run that ends in a real request
                    # digest: expose the exact inputs it covered, and when the
                    # request rolled a default, the pin that reproduces them.
                    readiness["target"].update(
                        provider_binding=admitted.provider_binding,
                        request_sha256=_paid_machine_request(
                            placement_policy, {**files, "workflow_inputs": bindings}, metadata,
                            controls.get("idempotency_context")),
                        bound_inputs=dict(sent_inputs))
                    if type(sent_seed) is int and 'seed' not in inputs:
                        readiness["fixes"] = [_seed_pin_fix(sent_seed, retry), *readiness["fixes"]]
                    if not readiness["fixes"]:
                        machine = admitted.registry.entry(admitted.contribution, source_digest=admitted.digest)
                        try:
                            review = machine.quote_review()
                        except (OSError, ValueError) as exc:
                            raise GenerationInputError(
                                "The selected deployment or reference price changed or is unavailable. "
                                "Have the operator verify the pin and re-quote before approval.") from exc
                        if review is not None:
                            readiness["fixes"] = [review]
                    return readiness

                controls["idempotency_key"] = _paid_machine_key(
                    placement_policy, project=controls["project"], inputs={**files, "workflow_inputs": bindings},
                    metadata=metadata, authority=controls.get("idempotency_context"),
                    idempotency_key=controls.get("idempotency_key"))
                pending.transfer(files, controls, admitted)
            result = _timed_generation_invocation(self.workflow,
                **({'after_outputs_job': hook_job} if hook_job else {}),
                **files,
                # Carry explicit native bindings through the executor as well
                # as the sealed graph. The attached runner chooses a fresh
                # seed when no seed binding is supplied. Media bindings are
                # supplied separately by the staged asset manifest.
                workflow_inputs=bindings,
                # The managed client is for preparation and inventory. Passing its
                # loopback URL as an attached endpoint bypasses managed alignment
                # and lifecycle ownership in the action.
                comfy_url=(target_client.target.url if placement.kind == 'attached' and target_client is not None else None),
                placement_policy=placement_policy,
                generation_intent=_declared_output_intent(workflow, modality=modality, metadata=metadata),
                variant_context=variant_context,
                **controls,
            )
        if controls.get('wait') is False:
            return _apply_destination(result, _destination, client=controls.get('client'))
        generated = _reconstruct_generation_result(result)
        # The Runtime result carries no seed; report the one this call bound and sent,
        # which the executor posts as is. A workflow without a seed input keeps the default 0.
        if type(sent_seed) is int:
            generated.seed_used = sent_seed
        return _apply_destination(generated, _destination, client=controls.get('client'),
                                  task_id=result.kernel_task_id)

    @staticmethod
    def _select_grouped_tool(modality: str, *, selector: str | None, mode: str | None, engine: str | None,
                             inputs: dict[str, Any], client: Any, expect: str | None, discovery: Any):
        """Resolve a grouped tool once: ``(selection, inputs for its implementation)``, or ``(None, inputs)``.

        An explicit selector (``TOOL`` or ``TOOL@IMPLEMENTATION``), else the slot's pin or pack default,
        decides the tool by the same order as everywhere else. ``discovery`` is the request's own entry
        discovery, so an id that already names a catalog model or a ready template refuses there rather
        than being answered by a tool that shares it. Nothing here touches a provider: an ambiguous,
        conflicting or stale selection refuses before any is contacted.
        """
        from astrid.core.extensions.registry import ExtensionRegistry
        from astrid.core.generation import entries as workflow_entries
        from astrid.core.generation import settings as generation_settings

        registry = ExtensionRegistry().load()
        tools = workflow_entries.grouped_entries(registry=registry)
        if selector is not None:
            if not workflow_entries.grouped_rows_for(selector, registry=registry):
                return None, inputs
        elif not any(row['kind'] == modality for row in tools):
            return None, inputs
        pins = generation_settings.read_snapshot(client).content.get('defaults', {})
        if selector is not None:
            selection = workflow_entries.select_grouped(
                selector, kind=modality, mode=mode, engine=engine, pins=pins, registry=registry,
                expect=expect, _discovery=discovery)
        else:
            selection = None
            for slot_mode in workflow_entries.grouped_slot_modes(modality, inputs, mode):
                selection = workflow_entries.select_grouped(
                    None, kind=modality, mode=slot_mode, engine=engine, pins=pins, registry=registry,
                    expect=expect, _discovery=discovery)
                if selection is not None:
                    break
            if selection is None:
                return None, inputs
        try:
            return selection, workflow_entries.validate_grouped_inputs(selection, inputs, registry=registry)
        except ValueError as exc:
            raise GenerationInputError(str(exc), entry=workflow_entries.describe_grouped(
                selection['tool'], selection['mode'], registry=registry, pins=pins, _native=True)) from exc

    @staticmethod
    def _resolve_managed_operation(*, execution: str, model: str | None, mode: str | None,
                                   modality: str, expect: str | None, registry: Any,
                                   project_root: Any, extra_pack_roots: tuple[str, ...]) -> tuple[dict[str, Any], builtins.list[dict[str, Any]]]:
        """Bind one explicitly selected managed operation: ``(operation, compatible operations)``.

        The selected backend's own declaration supplies its provider credential
        and its submit, poll and media destinations. A slot that backend does
        not serve, a credential the caller has not provided for it, and a model
        whose bound operation has changed since the preview are each refused
        here, naming what would work, before the provider or the workspace is
        contacted.
        """
        from astrid.core.contracts.errors import AstridError
        from astrid.core.generation import listing
        from astrid.core.generation.backends.registry import load_default_generation_backend_registry
        from astrid.core.util.credentials_scope import CredentialsScope

        from astrid.sdk.exceptions import CapabilityPreconditionError

        discovery_kwargs: dict[str, Any] = {"extra_pack_roots": tuple(extra_pack_roots)}
        if project_root is not None:
            discovery_kwargs["project_root"] = project_root
        backends = load_default_generation_backend_registry(**discovery_kwargs)
        operations = listing.compatible_operations(
            execution, modality=modality, registry=registry, backends=backends,
        )
        if model is None or mode is None:
            raise CapabilityValidationError(
                f"{execution} runs one advertised operation; name the model and mode to preview "
                f"or submit it. Available: "
                + ", ".join(f"{item['model']}@{item['mode']}" for item in operations)
            )
        try:
            operation = listing.managed_operation(
                execution, model=model, mode=mode, modality=modality,
                registry=registry, backends=backends,
            )
        except AstridError as exc:
            raise CapabilityValidationError(
                f"{exc.cause} " + (f"Available: {', '.join(exc.valid_options)}." if exc.valid_options else ""),
                details={"entry": model, "mode": mode, "execution": execution,
                         "valid_options": list(exc.valid_options)},
            ) from exc
        if expect is not None and expect != operation["digest"]:
            raise GenerationInputError(
                f"the {execution} operation for model {model!r} mode {mode!r} changed after this "
                f"preview (previewed {expect}, now {operation['digest']}); re-run the preview"
            )
        try:
            CredentialsScope.get_local(operation["provider"])
        except AstridError as exc:
            raise CapabilityPreconditionError(
                f"{execution} operation {operation['model']}@{operation['mode']} needs "
                f"{operation['credential']}; set it and retry. Nothing was sent."
            ) from exc
        return operation, operations

    @staticmethod
    def _resolve_public_entry(*, entry: str, model: str | None,
                              mode: str | None, modality: str,
                              inputs: Mapping[str, Any], registry: Any, discovery: Any):
        if model is not None and model != entry:
            raise CapabilityValidationError("model and entry select different generation entries")
        description = None
        try:
            description = discovery.describe_entry(entry, mode=mode, registry=registry, _native=True)
            description, values = discovery.resolve_entry_inputs(
                entry, dict(inputs), mode=mode, kind=modality, registry=registry,
            )
        except (ValueError, KeyError) as exc:
            raise GenerationInputError(str(exc), entry=description) from exc
        from astrid.core.generation.availability import require_entry_available
        require_entry_available(description, description['mode'])
        if description.get("action"):
            raise CapabilityPreconditionError(
                "action-backed generation requires a Runtime-admitted parent; "
                "the tracked parent interface is not yet available"
            )
        return description, values

    def generate(self, entry: str | None = None, inputs: Mapping[str, Any] | None = None,
                 placement: str | None = None, destination: Mapping[str, Any] | None = None,
                 **options: Any) -> Any:
        """The one generation front door: ``generate(entry, inputs, placement)``.

        The kind (image, video or audio) is read from the entry's own declaration, so this is the
        one place that refuses an unknown entry or malformed inputs. ``image``, ``video`` and
        ``audio`` remain as the typed aliases that pin a kind. ``destination`` says where the
        result goes — lineage, promotion and timeline placement — in this one call (Plan 37).
        """
        if entry is None:
            raise CapabilityValidationError("generate requires an entry")
        if inputs is not None and not isinstance(inputs, Mapping):
            raise CapabilityValidationError("generate inputs must be an object")
        if inputs is not None and "destination" in inputs:
            raise CapabilityValidationError("pass destination to generate, outside model inputs")
        from astrid.core.generation.entries import _EntryDiscovery

        sdk_module = importlib.import_module(self.sdk_module_name)
        project_root = options.get('project_root')
        extra_pack_roots = options.get('extra_pack_roots', ())
        scoped = project_root is not None or extra_pack_roots
        load_registry = partial(sdk_module._load_model_registry,
                                project_root=project_root, extra_pack_roots=extra_pack_roots)
        discovery = _EntryDiscovery(load_registry=None if scoped else load_registry)
        from astrid.core.generation.entries import grouped_rows_for
        try:
            registry = load_registry() if scoped else discovery.registry
            tool_rows = grouped_rows_for(entry)
            if tool_rows:
                kind = tool_rows[0]["kind"]
            else:
                description = discovery.describe_entry(entry, mode=options.get('mode'), registry=registry, _native=True)
                kind = description["kind"]
        except (KeyError, ValueError) as exc:
            raise CapabilityValidationError(str(exc)) from exc
        method = self._typed_command(kind, discovery, registry=registry)
        # Older typed aliases accept only their existing generation fields.
        if destination is not None:
            options["destination"] = destination
        return method(entry=entry, placement=placement, **dict(inputs or {}), **options)

    def _typed_command(self, modality, discovery, *, registry=None):
        """Bind this command's discovery to a built-in typed alias."""
        method = getattr(self, modality)
        base_alias = _BUILTIN_TYPED_ALIASES[modality]
        if (getattr(method, '__func__', None) is not base_alias
                or getattr(self._media_request, '__func__', None) is not _BUILTIN_MEDIA_REQUEST):
            return method

        from inspect import signature
        parameters = signature(method)

        def generate(**kwargs):
            # Bind the public arguments before passing command-owned state separately.
            arguments = parameters.bind(**kwargs).arguments
            inputs = arguments.pop('inputs', {})
            return self._generate_resolved_media(modality, discovery, registry, **arguments, **inputs)

        return generate

    @_generation_boundary
    def image(
        self,
        *,
        model: str | None = None,
        entry: str | None = None,
        placement: str | None = None,
        mode: str | None = None,
        execution: str | None = None,
        engine: str | None = None,
        consent: tuple[str, ...] = (),
        wait: bool = True,
        out: Path | str | None = None,
        project: str | None = None,
        client: Any | None = None,
        destination: Mapping[str, Any] | None = None,
        recovery_path: Path | str | None = None,
        project_root: str | Path | None = None,
        extra_pack_roots: tuple[str, ...] = (),
        banodoco_config: Any | None = None,
        active_theme: str | Path | None = None,
        include_missing_roots: bool = False,
        brief: Path | str | None = None,
        dry_run: bool = False,
        check_binaries: bool = False,
        python_exec: str | None = None,
        verbose: bool = False,
        argv: tuple[str, ...] = (),
        align: str | None = None,
        **inputs: Any,
    ) -> Any:
        arguments = {key: value for key, value in locals().items() if key not in {"self", "inputs"}}
        return self._media_request("image", **arguments, **inputs)

    def _media_request(self, modality: str, **kwargs: Any) -> Any:
        return self._media_request_impl(modality, None, None, **kwargs)

    @_generation_boundary
    def _generate_resolved_media(self, modality: str, discovery: Any, registry: Any, /, **kwargs: Any) -> Any:
        return self._media_request_impl(modality, discovery, registry, **kwargs)

    def _media_request_impl(
        self,
        modality: str,
        discovery: Any,
        registry: Any,
        /,
        *,
        model: str | None = None,
        request: str | Mapping[str, Any] | None = None,
        asset_map: str | Mapping[str, Any] | None = None,
        resume: bool = False,
        entry: str | None = None,
        placement: str | None = None,
        mode: str | None = None,
        execution: str | None = None,
        engine: str | None = None,
        consent: tuple[str, ...] = (),
        wait: bool = True,
        out: Path | str | None = None,
        project: str | None = None,
        client: Any | None = None,
        destination: Mapping[str, Any] | None = None,
        recovery_path: Path | str | None = None,
        project_root: str | Path | None = None,
        extra_pack_roots: tuple[str, ...] = (),
        banodoco_config: Any | None = None,
        active_theme: str | Path | None = None,
        include_missing_roots: bool = False,
        brief: Path | str | None = None,
        dry_run: bool = False,
        check_binaries: bool = False,
        python_exec: str | None = None,
        verbose: bool = False,
        argv: tuple[str, ...] = (),
        align: str | None = None,
        **inputs: Any,
    ) -> Any:
        kind = _MEDIA_KINDS[modality]
        # The backend the caller named, captured before its entry's catalog
        # declaration replaces ``execution`` below. Only a backend the caller
        # selected explicitly is admitted as one advertised managed operation;
        # a catalog-declared execution keeps the ordinary provider route.
        requested_execution = execution
        # The digest a dry run returned for a grouped tool; a different selection now refuses before any provider.
        expect_selection = inputs.pop('expect_selection', None)
        # The digest a preview returned for one explicit managed operation; a
        # changed model, endpoint or route refuses before any provider.
        expect_operation = inputs.pop('expect_operation', None)
        if kind.retire_inputs_first:
            _reject_retired_generation_inputs(inputs)
        _reject_claim_controls(inputs)
        inputs = _public_input_values(inputs)
        _reject_claim_controls(inputs)
        controls = _modality_controls(engine=engine, consent=consent, align=align)
        if not kind.retire_inputs_first:
            _reject_retired_generation_inputs(inputs)
        inputs.update({name: value for name, value in
                       (("request", request), ("asset_map", asset_map)) if value is not None})
        sdk_module = importlib.import_module(self.sdk_module_name)
        from astrid.core.generation.entries import _EntryDiscovery

        scoped = project_root is not None or extra_pack_roots
        load_registry = partial(sdk_module._load_model_registry,
                                project_root=project_root, extra_pack_roots=extra_pack_roots)
        if discovery is None:
            discovery = _EntryDiscovery(load_registry=None if scoped else load_registry)
        # The grouped selection names an ordinary entry or a tool by the same id, so it reads the
        # request's own discovery: an id that already names a catalog entry or a ready template
        # refuses there instead of being answered by a pack tool that shares it (R1.3).
        selector = entry if entry is not None else model
        selection, inputs = self._select_grouped_tool(
            modality, selector=selector, mode=mode, engine=engine,
            inputs=inputs, client=client, expect=expect_selection, discovery=discovery)
        if selection is None and expect_selection is not None:
            raise GenerationInputError('expect_selection names a grouped tool selection, and this request selects none')
        if selection is not None:
            # The qualified tool, owner and implementation are fixed here. From this point the
            # request is the ordinary one for the implementation's own entry.
            model = None if model == selector else model
            entry, mode = selection['entry'], selection['mode']
        kind.check_prompt(model=model, entry=entry, inputs=inputs)

        def command_registry():
            if scoped:
                return load_registry()
            return discovery.registry

        def entry_lookup(identifier):
            return timed_call('entry lookup', discovery.find_entry, identifier)

        entry_source = None
        if entry is None and model is not None:
            # Preserve the workflow lookup's user precedence for either selector.
            manifest = entry_lookup(model)
            if manifest is not None and manifest.get('source') == 'user-entry':
                entry_source = 'workflow'
        if entry is not None:
            if registry is None:
                registry = command_registry()
            codex_inputs = {}
            if modality == "image" and execution == "codex":
                codex_inputs = {name: inputs.pop(name) for name in ("codex_model", "reasoning") if name in inputs}
            description, inputs = timed_call("entry lookup", self._resolve_public_entry,
                entry=entry, model=model, mode=mode, modality=modality,
                inputs=inputs, registry=registry, discovery=discovery,
            )
            inputs.update(codex_inputs)
            entry_source = description["source"]
            model, mode = entry, description["mode"]
        if entry_source == "workflow" and placement is None:
            placement = "auto"
        prepared_destination = None
        if destination is not None:
            # Plan 37 G4 requirement 1: parse, resolve and preflight before
            # anything is admitted, so a refusal leaves no run, no task row and
            # no timeline flight behind. The project these read-only checks
            # name is the one the invocation will own.
            _, destination_project = _resolve_invoke_project(
                client=client, out=out, project=project, project_root=project_root, dry_run=dry_run)
            prepared_destination = _prepare_destination(
                destination, client=client, project=destination_project, modality=modality,
                output_count=_destination_output_count(inputs), wait=wait)
            project = destination_project
        if registry is None:
            registry = command_registry()
        # Engine selects the ComfyUI target resolver; establish that selector
        # before resolving a catalog execution so provider entries can consume
        # ``auto`` without it being reintroduced as a target afterward.
        if engine is not None and placement is None:
            placement = "auto"
        declared_entry = None
        if model is not None and entry_source != "workflow":
            try:
                declared_entry = registry.get(model)
            except KeyError:
                pass
        resolved_mode, explicit_openai = kind.resolve_mode(
            sdk_module, model=model, mode=mode, execution=execution, inputs=inputs,
            resume=resume, recovery_path=recovery_path, placement=placement,
            entry_lookup=entry_lookup,
        )
        # Catalog entries declare their execution in the selected mode. Resolve
        # that declaration before interpreting placement so provider entries
        # keep their existing SDK route when placement is omitted or ``auto``.
        # A concrete placement only applies to the local ComfyUI route.
        resolved_execution = None
        if declared_entry is not None:
            resolved_mode = kind.finish_mode(
                sdk_module, model=model, model_entry=declared_entry, mode=mode,
                resolved_mode=resolved_mode, explicit_openai=explicit_openai,
            )
            resolved_execution = sdk_module._resolve_execution(
                declared_entry, resolved_mode, execution, model=model, engine=engine,
            )
            if resolved_execution != "local":
                if placement not in (None, "auto"):
                    raise CapabilityValidationError(
                        f"entry {model!r} declares execution {resolved_execution!r}; "
                        "valid placements: omitted or 'auto'",
                        details={"entry": model, "execution": resolved_execution,
                                 "valid_placements": [None, "auto"]},
                    )
                execution = resolved_execution
                placement = None
            elif placement is None:
                # Omitted placement and ``auto`` enter the same resolver below.
                placement = "auto"
        # A catalog-free Codex image request names no catalog entry, so nothing
        # above resolves its execution from a placement. Codex drives its own
        # image tool and never selects a local ComfyUI workflow, so a placement
        # selector is not meaningful: clear it before the placement branch, as a
        # non-local catalog entry does above.
        catalog_free_codex = modality == "image" and model is None and execution == CODEX_EXECUTION
        if catalog_free_codex:
            placement = None
        if placement is not None:
            kind.check_target_mode(mode=resolved_mode)
            return self._generate_on_target(
                registry=registry, model=model, mode=resolved_mode, modality=modality,
                _discovery=discovery, placement=placement, execution=execution, inputs=inputs, dry_run=dry_run,
                client=client, out=out, project=project, project_root=project_root,
                _destination=prepared_destination,
                extra_pack_roots=extra_pack_roots, banodoco_config=banodoco_config,
                active_theme=active_theme, include_missing_roots=include_missing_roots,
                brief=brief, check_binaries=check_binaries, python_exec=python_exec,
                verbose=verbose, argv=argv,
                **controls, **({'wait': False} if not wait else {}),
                **({'recovery_path': recovery_path} if recovery_path is not None else {}),
                **({'resume': True} if resume else {}),
                **({'_selection': selection} if selection is not None else {}),
            )
        kind.check_explicit_target(recovery_path=recovery_path, resume=resume, wait=wait)
        if kind.speech_mode is not None and resolved_mode == kind.speech_mode:
            if prepared_destination is not None:
                # The speech route has no lineage to append to and no placement to
                # commit, so a destination is refused by name rather than resolved and
                # dropped (R2.1). Refusal style matches _speech_inputs_from_audio_request.
                from astrid.core.generation.destination import DESTINATION_UNSUPPORTED_FOR_MODE

                raise CapabilityValidationError(
                    "generate.audio(mode='tts') does not accept a destination; the "
                    "exact-text speech route has no generation to append a variant to and "
                    "no managed output to place on a timeline; pass destination only for "
                    "image, video or non-speech audio generation.",
                    details={"code": DESTINATION_UNSUPPORTED_FOR_MODE},
                )
            return _speech_invoke(
                self, inputs=inputs, client=client, out=out, project=project,
                project_root=project_root, extra_pack_roots=extra_pack_roots,
                banodoco_config=banodoco_config, active_theme=active_theme,
                include_missing_roots=include_missing_roots, brief=brief, dry_run=dry_run,
                check_binaries=check_binaries, python_exec=python_exec, verbose=verbose, argv=argv,
            )
        # Codex needs no catalog model: a catalog model is not a Codex model, so
        # the entry is synthesized and nothing catalog-bound is selected.
        if catalog_free_codex and inputs.get("shot_generation_recipe") is not None:
            raise CapabilityValidationError(
                "a shot_generation_recipe binds a catalog model; pass "
                "model=<the recipe's generator.model> with execution='codex'"
            )
        if model is None and not catalog_free_codex:
            raise CapabilityValidationError("model is required when target is omitted")
        model_entry = declared_entry
        if catalog_free_codex:
            model_entry = _codex_catalog_free_entry(resolved_mode)
        elif model_entry is None:
            try:
                model_entry = registry.get(model)
            except KeyError as exc:
                raise CapabilityValidationError(str(exc)) from exc
        if resolved_mode is None:
            resolved_mode = kind.finish_mode(
                sdk_module, model=model, model_entry=model_entry, mode=mode,
                resolved_mode=resolved_mode, explicit_openai=explicit_openai,
            )
        if resolved_execution is None:
            resolved_execution = sdk_module._resolve_execution(
                model_entry,
                resolved_mode,
                execution,
                model=model,
                engine=engine,
            )
        # An explicitly selected managed backend is admitted as one advertised
        # operation: its own credential and its own submit, poll and media
        # routes are bound here, and everything the operation cannot serve is
        # refused before any contact with the provider or the workspace. A
        # catalog-declared execution is not an explicit selection, so it is
        # never bound to a provider credential at preview.
        managed_operation = None
        managed_operations: list[dict[str, Any]] = []
        if requested_execution is not None and resolved_execution not in ("local", CODEX_EXECUTION):
            managed_operation, managed_operations = self._resolve_managed_operation(
                execution=resolved_execution, model=model, mode=resolved_mode, modality=modality,
                expect=expect_operation, registry=registry,
                project_root=project_root, extra_pack_roots=extra_pack_roots,
            )
        if resolved_execution == "codex":
            if inputs.get("image_ref") is not None:
                inputs["image_ref"], project = _prepare_codex_image_ref(
                    inputs["image_ref"], client=client, project=project,
                    project_root=project_root, dry_run=dry_run,
                )
            extra_refs = inputs.get("extra_refs") or []
            if not isinstance(extra_refs, list) or len(extra_refs) > 4:
                raise CapabilityValidationError("Codex extra_refs must be a list of at most four references")
            prepared_refs = []
            for index, reference in enumerate(extra_refs):
                role = reference.get("role") if isinstance(reference, Mapping) else None
                ref_value = (
                    reference.get("ref") or reference.get("path") or reference.get("digest")
                    or reference.get("object_id")
                    if isinstance(reference, Mapping) else reference
                )
                if ref_value is None:
                    raise CapabilityValidationError(f"Codex extra_refs[{index}] needs a managed descriptor or path")
                prepared, project = _prepare_codex_image_ref(
                    ref_value, client=client, project=project,
                    project_root=project_root, dry_run=dry_run,
                )
                prepared_item = dict(prepared) if isinstance(prepared, Mapping) else {"digest": prepared}
                if role is not None:
                    prepared_item["role"] = role
                prepared_refs.append(prepared_item)
            if "extra_refs" in inputs:
                inputs["extra_refs"] = prepared_refs
        from astrid.core.generation.preflight import (
            require_local_generation_readiness,
            validate_generation_request,
        )

        kind.check_recipe(inputs=inputs, model=model, resolved_mode=resolved_mode,
                          resolved_execution=resolved_execution)
        validate_generation_request(
            registry,
            model=model,
            mode=resolved_mode,
            execution=resolved_execution,
            inputs={"model": model, "mode": resolved_mode, **inputs},
            modality=modality,
            required_features=kind.required_features(resolved_mode=resolved_mode, inputs=inputs),
        )
        if resolved_execution == "local":
            # This read-only check must happen before destination resolution
            # and invoke/admission.  It reports missing local installation
            # prerequisites without creating a run, task, or staging tree.
            require_local_generation_readiness(
                model_entry,
                resolved_mode,
                python_executable=python_exec,
            )
        invoke_out, invoke_project = _resolve_invoke_project(
            client=client,
            out=out,
            project=project,
            project_root=project_root,
            dry_run=dry_run,
        )
        variant_context = prepared_destination.variant_context if prepared_destination else None
        result = self._invoke(
            kind.capability,
            kind="executor",
            **({'variant_context': variant_context} if variant_context is not None else {}),
            client=client,
            project_root=project_root,
            extra_pack_roots=extra_pack_roots,
            banodoco_config=banodoco_config,
            active_theme=active_theme,
            include_missing_roots=include_missing_roots,
            out=invoke_out,
            project=invoke_project,
            inputs={
                **({"model": model} if model is not None else {}),
                "mode": resolved_mode,
                "execution": resolved_execution,
                **inputs,
            },
            brief=brief,
            dry_run=dry_run,
            check_binaries=check_binaries,
            python_exec=python_exec,
            verbose=verbose,
            argv=argv,
            **({'wait': False} if not wait else {}),
            **({'recovery_path': recovery_path} if recovery_path is not None else {}),
        )
        if managed_operation is not None and dry_run and isinstance(result, Mapping):
            # The preview names the operation it bound: the provider, the one
            # credential it needs, the submit, poll and media destinations it may
            # reach, and every other operation this backend serves.
            result = {**result, "operation": managed_operation,
                      "compatible_operations": managed_operations}
        if dry_run:
            return result
        if not wait:
            return _apply_destination(result, prepared_destination, client=client)
        return _apply_destination(
            _reconstruct_generation_result(result), prepared_destination,
            client=client, task_id=result.kernel_task_id,
        )

    @_generation_boundary
    def video(
        self,
        *,
        model: str | None = None,
        entry: str | None = None,
        placement: str | None = None,
        mode: str | None = None,
        execution: str | None = None,
        engine: str | None = None,
        consent: tuple[str, ...] = (),
        wait: bool = True,
        request: str | Mapping[str, Any] | None = None,
        asset_map: str | Mapping[str, Any] | None = None,
        out: Path | str | None = None,
        project: str | None = None,
        client: Any | None = None,
        destination: Mapping[str, Any] | None = None,
        recovery_path: Path | str | None = None,
        resume: bool = False,
        project_root: str | Path | None = None,
        extra_pack_roots: tuple[str, ...] = (),
        banodoco_config: Any | None = None,
        active_theme: str | Path | None = None,
        include_missing_roots: bool = False,
        brief: Path | str | None = None,
        dry_run: bool = False,
        check_binaries: bool = False,
        python_exec: str | None = None,
        verbose: bool = False,
        argv: tuple[str, ...] = (),
        align: str | None = None,
        **inputs: Any,
    ) -> Any:
        arguments = {key: value for key, value in locals().items() if key not in {"self", "inputs"}}
        return self._media_request("video", **arguments, **inputs)

    @_generation_boundary
    def audio(
        self,
        *,
        model: str | None = None,
        entry: str | None = None,
        placement: str | None = None,
        mode: str | None = None,
        execution: str | None = None,
        engine: str | None = None,
        consent: tuple[str, ...] = (),
        wait: bool = True,
        out: Path | str | None = None,
        project: str | None = None,
        client: Any | None = None,
        destination: Mapping[str, Any] | None = None,
        recovery_path: Path | str | None = None,
        resume: bool = False,
        project_root: str | Path | None = None,
        extra_pack_roots: tuple[str, ...] = (),
        banodoco_config: Any | None = None,
        active_theme: str | Path | None = None,
        include_missing_roots: bool = False,
        brief: Path | str | None = None,
        dry_run: bool = False,
        check_binaries: bool = False,
        python_exec: str | None = None,
        verbose: bool = False,
        argv: tuple[str, ...] = (),
        align: str | None = None,
        **inputs: Any,
    ) -> Any:
        arguments = {key: value for key, value in locals().items() if key not in {"self", "inputs"}}
        return self._media_request("audio", **arguments, **inputs)


# Keep the original methods, even if the class is later patched by an integrator.
_BUILTIN_TYPED_ALIASES = {name: getattr(GenerationFacade, name) for name in ("image", "video", "audio")}
_BUILTIN_MEDIA_REQUEST = GenerationFacade._media_request

generate = GenerationFacade()


def defaults(*, client=None):
    """Every ``(kind, mode)`` slot with its resolved entry, where it came from, and the other candidates."""
    return generate.defaults(client=client)


def set_default(kind, mode, entry, *, pack=None, client=None):
    """Pin ``entry`` as the user's default for ``kind``/``mode``."""
    return generate.set_default(kind, mode, entry, pack=pack, client=client)


def unset_default(kind, mode, *, client=None):
    """Remove the user's pin for ``kind``/``mode``."""
    return generate.unset_default(kind, mode, client=client)

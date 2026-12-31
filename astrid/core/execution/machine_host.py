"""Plan 32 R18-5.1. Run a generation job with the host's admitted owner and machine.

The generic host keeps the discovery scope, output harvest and terminal publication.
A retained machine can leave one deferred finalizer for the host to run after publication.
"""
from __future__ import annotations

import inspect
import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from runtime_protocol.dirfd import filesystem

from .host_errors import HostCancelled, HostError
from .machine_attempts import SQLiteMachineAttemptJournal, SubmissionUncertain
from .machine_run import MachineAttempt, MachineRunError

if TYPE_CHECKING:
    # Annotation-only: ``placement`` is imported where it is used so the host can run
    # without loading the generation SDK.
    from astrid.core.generation.placement import PaidCallApproval

_LOGGER = logging.getLogger(__name__)


def execution_receipt(task_data, fetched, *, outcome, task_id, attempt_id):
    """Compose and validate the shared execution receipt for one rented run.

    The rented transport keeps its own fetch and custody implementation; this
    is only its adapter onto the one contract in
    :mod:`astrid.sdk.execution_receipt`. ``fetched["files"]`` holds the
    digest-verified inventory the RunPod transport installed (SP-35: a failed
    fetch leaves nothing at the destination), so it is the exact authority for
    the receipt's content digests. A ``not_fetched`` outcome proves no output
    was published and therefore carries none.
    """
    from astrid.sdk.execution_receipt import (
        RENTED_TRANSPORT,
        build_execution_receipt,
        output_digests_from_files,
    )
    from astrid.sdk.execution_request import execution_request_from_task

    files = {str(name): str(path) for name, path in (fetched or {}).get("files", {}).items()}
    return build_execution_receipt(
        execution_request_from_task(task_data),
        transport=RENTED_TRANSPORT,
        outcome=outcome,
        outputs=output_digests_from_files(files) if files else (),
        task_id=task_id,
        attempt_id=attempt_id,
    )


def prepare_machine_inputs(terminal, inputs, build_context, baseline):
    """Carry the host's immutable input witness across the machine dispatch boundary."""
    if "build_execution_context" in inputs and build_context is None:
        raise HostError("machine build requires an admitted commitment")
    terminal["machine_input_baseline"] = baseline


def require_admitted_engine(engine):
    """Plan 12 E1: refuse an engine no admitted generation.engine implements, before any claim."""
    if engine is None:
        return
    from astrid.core.generation.entries import DuplicateEngineError, engine_table
    from astrid.core.generation.targets import canonical_engine

    try:
        name = canonical_engine(engine)
    except ValueError as exc:
        raise HostError(str(exc)) from exc
    try:
        table = engine_table()
    except DuplicateEngineError as exc:
        raise HostError(str(exc)) from exc
    if not callable(getattr(table.get(name), "execute", None)):
        raise HostError(f"no admitted generation.engine contribution implements {name!r}")


# A paid refusal names the one field that disagreed: it is a custody refusal, never a retry.
# The quoted dry run is the cheapest record of the request digest, so its hint names the seed
# pin and the input files that change it.
_QUOTE_REPLAY_HINT = ("hint: ensure all inputs including --input seed=<N> and input file contents "
                      "match the quoted dry-run")
# (MachineAttempt field, the dimension a person can act on)
_APPROVAL_IDENTITY = (("account_id", "provider account"), ("project_id", "project"),
                      ("provider_binding", "machine/pack binding"))


def _paid_mismatch(dimension: str) -> HostError:
    """One refusal naming the exact approved dimension that disagreed."""
    hint = f" ({_QUOTE_REPLAY_HINT})" if dimension == "build or inputs" else ""
    return HostError(f"paid execution differs from the approved {dimension}{hint}")


def _check_paid_job(job, task_data, metadata):
    """Rebuild the approved request using host evidence, never worker declarations."""
    from astrid.core.generation.placement import PaidCallApproval, paid_request_sha256

    from .build_commitment import retain_context
    from .generic_host import _admitted_task_spec
    from .machine_attempts import SubmissionUncertain, paid_submission_pending

    attempt = job.require_attempt()
    authority = _admitted_task_spec(task_data).get("authority_context", {})
    build = retain_context(authority, task_id=attempt.task_id, attempt_id=attempt.attempt_id)
    execution = {k: v for k, v in job.inputs.items() if k not in job.files}
    context = execution.pop("build_execution_context", None)
    if build is not None and len(build.output_roles) != 1:
        raise HostError("paid execution requires a single admitted build output")
    if context != (build.for_role(build.output_roles[0]) if build is not None else None):
        raise HostError("paid execution differs from the admitted build")
    try:
        approval = PaidCallApproval.read(job.policy["approval_ref"])
        request = paid_request_sha256(
            policy=job.policy, metadata=metadata, files=job.input_identity, execution=execution,
            build_commitment=authority.get("build_commitment"),
        )
    except (TypeError, ValueError) as exc:
        if paid_submission_pending(job.policy["approval_ref"], attempt=attempt):
            raise SubmissionUncertain(f"{exc} with an outstanding provider call") from exc
        raise HostError(str(exc)) from exc
    for attribute, dimension in _APPROVAL_IDENTITY:
        if getattr(approval, attribute) != getattr(attempt, attribute):
            raise _paid_mismatch(dimension)
    if approval.request_sha256 != request:
        raise _paid_mismatch("build or inputs")


class _PaidCallJournal(SQLiteMachineAttemptJournal):
    """One budget can fund only one host-admitted attempt, even across task retries."""

    def __init__(self, attempt, *, approval_ref, excluded_roots):
        super().__init__(attempt, excluded_roots=excluded_roots)
        self._approval_ref = approval_ref

    def reserve_submit(self, attempt):
        from astrid.core.generation.placement import PaidCallApproval

        def current_approval():
            # Read the host-held record again each time: the account file can
            # be replaced and the clock can pass expiry while we wait.
            try:
                approval = PaidCallApproval.read(self._approval_ref)
            except ValueError as exc:
                raise HostError(str(exc)) from exc
            for attribute, dimension in _APPROVAL_IDENTITY:
                if getattr(approval, attribute) != getattr(attempt, attribute):
                    raise _paid_mismatch(dimension)
            return approval

        # Commit the grant before the ordinary submit intent. A crash between
        # them leaves only this same attempt eligible for the insert race.
        with self._transaction(attempt) as db:
            self._bind_paid_call(db, attempt, self._approval_ref)
            current_approval()
        winner = super().reserve_submit(attempt)
        if winner:
            # A competing writer can delay the submit transaction past expiry
            # or an account replacement. Never check the earlier object.
            current_approval()
        return winner


@dataclass(frozen=True)
class AdmittedScriptCall:
    """The exact paid script request one approval binds: bytes, provider, model, destination, bound."""

    approval_ref: str
    project_id: str
    provider_binding: str
    script_sha256: str
    provider: str
    model: str
    destination: str
    vertex_project: str
    location: str
    operation: str
    estimated_cost_usd_micros: int
    max_calls: int
    prompt: str = ""
    params: Mapping[str, Any] = field(default_factory=dict)
    placement: str = "machine"
    modality: str = "image"

    def request_sha256(self) -> str:
        from astrid.core.generation.placement import script_request_sha256

        try:
            return script_request_sha256(
                script_sha256=self.script_sha256, provider=self.provider, model=self.model,
                destination=self.destination, vertex_project=self.vertex_project, location=self.location,
                operation=self.operation, estimated_cost_usd_micros=self.estimated_cost_usd_micros,
                max_calls=self.max_calls, prompt=self.prompt, params=self.params,
                placement=self.placement, modality=self.modality)
        except (TypeError, ValueError) as exc:
            raise HostError(str(exc)) from exc

    def read_approval(self, *, excluded_roots: Sequence[Path] = ()) -> PaidCallApproval:
        """Read the host-held approval afresh and prove it funds exactly this request."""
        from astrid.core.generation.placement import PaidCallApproval

        if type(self.max_calls) is not int or self.max_calls != 1:
            raise HostError("paid script execution funds exactly one call")
        if type(self.estimated_cost_usd_micros) is not int or self.estimated_cost_usd_micros <= 0:
            raise HostError("paid script execution requires a positive estimated cost")
        try:
            approval = PaidCallApproval.read(self.approval_ref, excluded_roots=tuple(excluded_roots))
        except (TypeError, ValueError) as exc:
            raise HostError(str(exc)) from exc
        if (approval.project_id, approval.provider_binding) != (self.project_id, self.provider_binding):
            raise HostError("paid script execution differs from the approved project or provider binding")
        if approval.request_sha256 != self.request_sha256():
            raise HostError("paid script execution differs from the approved script, provider, model, "
                            "destination or request")
        if self.estimated_cost_usd_micros > approval.max_usd_micros:
            raise HostError("paid script execution exceeds the approved cost ceiling")
        return approval


def admit_paid_script_call(*, approval_ref: str, project_id: str, provider_binding: str, script_sha256: str,
                           provider: str, model: str, destination: str, vertex_project: str, location: str,
                           operation: str, estimated_cost_usd_micros: int, max_calls: int, prompt: str = "",
                           params: Mapping[str, Any] | None = None, placement: str = "machine",
                           modality: str = "image", consent: Iterable[str] = (),
                           excluded_roots: Sequence[Path] = ()) -> PaidCallApproval:
    """Admit a paid script run only with both the person's code consent and a matching approval.

    Code consent names the script's bytes; the approval funds one exact request.
    Neither implies the other.
    """
    from astrid.core.generation.placement import require_script_code_consent

    try:
        require_script_code_consent(consent, script_sha256)
    except (TypeError, ValueError) as exc:
        raise HostError(str(exc)) from exc
    return AdmittedScriptCall(
        approval_ref=approval_ref, project_id=project_id, provider_binding=provider_binding,
        script_sha256=script_sha256, provider=provider, model=model, destination=destination,
        vertex_project=vertex_project, location=location, operation=operation,
        estimated_cost_usd_micros=estimated_cost_usd_micros, max_calls=max_calls, prompt=prompt,
        params=dict(params or {}), placement=placement, modality=modality,
    ).read_approval(excluded_roots=excluded_roots)


# Every failure the host's own POST path can hand back once the submit slot is held: its own
# refusals and the transport's own classification (``AstridError`` and ``HostError`` are
# ``RuntimeError``s), the sockets, TLS sessions and pipes it opens, the payload and response
# handling that can refuse it, an HTTP client it cannot import, and a provider error it did
# not classify. The slot is the guard's boundary, so each one is an uncertain submission and
# never a retry.
_UNCERTAIN_POST_FAILURES: tuple[type[BaseException], ...] = (
    RuntimeError, OSError, ImportError, ValueError, TypeError, KeyError,
)


class PaidScriptCallGuard:
    """Let a paid script post exactly once per approval, then never again.

    ``call`` rereads the approval, takes the durable submit slot and runs the
    handler. The handler's ``before_post`` hook fires after its own handshake and
    token acquisition, immediately before the request leaves the host: it rechecks
    cancellation and the approval, then marks the transport boundary. The slot is
    the guard's own boundary: once it is won this attempt can never be retried, so
    every failure the guard did not itself refuse — wherever in the handler it
    happens — is reported as an uncertain submission. A replay never spends twice.
    """

    def __init__(self, post_handler: Callable[..., Mapping[str, Any]], *,
                 journal: SQLiteMachineAttemptJournal, attempt: MachineAttempt, call: AdmittedScriptCall,
                 excluded_roots: Sequence[Path] = (), cancelled: Callable[[], bool] | None = None) -> None:
        self._post = post_handler
        self._cancelled = cancelled
        self._journal = journal
        self._attempt = attempt
        self._call = call
        self._excluded_roots = tuple(excluded_roots)

    def __call__(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        return self.call(payload)

    def _read_bound_approval(self) -> None:
        """Reread the approval and require it to belong to this attempt's account and project."""
        approval = self._call.read_approval(excluded_roots=self._excluded_roots)
        for name, dimension in _APPROVAL_IDENTITY:
            if getattr(approval, name) != getattr(self._attempt, name):
                raise _paid_mismatch(dimension)

    def call(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        from astrid.core.foundation.hash import canonical_json_digest
        from astrid.core.generation.backends.vertex import (
            VertexTransportError,
            validate_vertex_generate_content_payload,
        )

        # A malformed or cost-multiplying payload is refused before it can burn the approval.
        try:
            validated = validate_vertex_generate_content_payload(payload)
        except VertexTransportError as exc:
            raise HostError(str(exc)) from exc
        attempt, journal = self._attempt, self._journal
        if self._cancelled and self._cancelled():
            raise HostCancelled("script execution cancelled before paid submission")
        self._read_bound_approval()
        if not journal.reserve_paid_script_call(attempt, approval_ref=self._call.approval_ref):
            if journal.call_id(attempt) is None:
                raise SubmissionUncertain("previous paid script submission has no durable completion")
            raise HostError("paid script call already submitted for this approval; refusing duplicate spend")
        # The approval is read again after the slot is won: a competing writer
        # can delay the reservation past expiry or an account replacement.
        self._read_bound_approval()

        def before_post() -> None:
            if self._cancelled and self._cancelled():
                raise HostCancelled("script execution cancelled immediately before paid POST")
            # Handshake, token acquisition and client setup take time: recheck owner, expiry and cancellation.
            self._read_bound_approval()
            journal.mark_paid_script_transport(attempt)
            if self._cancelled and self._cancelled():
                raise HostCancelled("script execution cancelled immediately before paid POST")

        try:
            if "before_post" in inspect.signature(self._post).parameters:
                response = self._post(validated, before_post=before_post)
            else:
                before_post()
                response = self._post(validated)
        except (HostError, MachineRunError):
            # The guard's own refusal, or one the handler already classified: cancellation,
            # a lost claim, an approval that no longer matches. A custody decision made
            # before any request leaves, never an uncertain submission.
            raise
        except _UNCERTAIN_POST_FAILURES as exc:
            # The submit slot is already held, so this attempt can never be retried: the
            # handler failed somewhere at or after the transport boundary — building its
            # client included — and the provider may have accepted the call. Only the type
            # is carried.
            raise SubmissionUncertain(f"the paid script request ended with {type(exc).__name__}") from None
        call_id = response.get("responseId") if isinstance(response, Mapping) else None
        if not isinstance(call_id, str) or not call_id.strip():
            call_id = canonical_json_digest(response)
        journal.commit_paid_script_call(attempt, call_id)
        return response


def admitted_generation_session(task_data):
    """The retained generation session this job's own admission names, if any.

    The one production reader of the tuple: the pod host applies the identical
    rule to the task it admits (``GenericPackHost._admitted_generation_session``),
    so the Runtime task envelope names the tuple either at the top level or
    inside its admitted ``spec``. ``None`` — every job whose admission names no
    session — keeps today's verified cold route.
    """
    raw = task_data.get("generation_session")
    spec = task_data.get("spec")
    if raw is None and isinstance(spec, Mapping):
        raw = spec.get("generation_session")
    return raw


def _admit_machine_job(owner, selected, task_data, policy, inputs, *, root, task_id, attempt_id, fence, terminal):
    """Bind the job to the same provider account before any machine work."""
    from . import phase_timing
    from .generic_host import _machine_align_mode, _task_generation_intent
    from .machine_attempts import admit_job
    from .machine_run import WORKFLOW_FILE_ENTRY, MachineJob

    session = admitted_generation_session(task_data)
    if session is not None:
        # Carry the session the job's own admission names into the job's policy:
        # this is the one site that both reads the admitted task and builds the
        # document ``Machine.start`` ships, so the pod command publishes the
        # job's frame instead of running the generation in its own process. A
        # job whose admission names no session is untouched: the cold route
        # stays the default, and an incomplete tuple fails closed on the machine.
        from astrid.packs.runpod.admitted_job import SESSION_KEY

        policy = {**policy, SESSION_KEY: session}

    if selected.paid and (selected.lifecycle != "per_call" or not isinstance(policy.get("approval_ref"), str)):
        # A manifest declaration and code approval grant no spending authority.
        raise HostError("machine requires approved paid execution before submission")
    if not selected.paid and "approval_ref" in policy:
        raise HostError("selected machine cannot use a paid call approval")
    metadata = (_task_generation_intent(task_data) or {}).get("metadata") or {}
    entry = metadata.get("model")
    if not isinstance(entry, str) or not entry or entry == WORKFLOW_FILE_ENTRY:
        entry = None
    legacy = selected.lifecycle is None
    timing = phase_timing.PhaseTiming() if legacy and policy.get("kind") == "runpod" else None
    job = MachineJob(
        entry=entry,
        mode=metadata.get("mode"),
        policy=policy,
        inputs={name: value for name, value in inputs.items() if value is not None},
        invocation_id=f"{task_id}:{attempt_id}:{fence}",
        task_id=str(task_id),
        attempt_id=str(attempt_id),
        scratch=root,
        progress_path=root / ".astrid-progress.json",
        align=_machine_align_mode(task_data),
        timing=timing,
        code_approvals=metadata.get("code_approvals", []),
    )

    # The admitted binding fixes the opaque account reference. Recheck it
    # after get(job=True), including the adapter's reference when supplied.
    if not legacy:
        account = getattr(owner, "provider_account_ref", None)
        if not isinstance(account, str) or not account.strip():
            raise HostError("machine binding has no admitted provider account")

    def get_provider():
        provider = owner.get(kind=policy["kind"], engine=policy.get("engine"),
                             preferences=policy.get("preferences"), job=True)
        if not legacy and (owner.provider_account_ref != account
                           or getattr(provider, "provider_account_ref", account) != account):
            raise HostError("machine binding changed its admitted provider account")
        return provider

    if not selected.paid:
        provider = get_provider()

    baseline = terminal.pop("machine_input_baseline", None)
    if not legacy or (baseline is not None and task_data.get("project_id")):
        if legacy:
            account = provider.lease_owner.selection.preferences.provider_account_ref
        contribution = selected.contribution
        binding = (str(contribution.path.parents[2]), contribution.ref, policy.get("pack_digest"))
        job = admit_job(
            job, account_id=account, project_id=task_data.get("project_id"),
            binding=binding, fence=fence, baseline=baseline or {},
            requirements=metadata.get("requirements"),
        )
    if selected.paid:
        _check_paid_job(job, task_data, metadata)
        provider = get_provider()
    return provider, job


def run_machine_job_in_scope(host, record, task_data, policy, target_context, inputs, *, root, output_root,
                             cancelled, cancel_signal, task_id, attempt_id, fence, terminal):
    """Bind the driver selected alongside its owner and return the fetched outputs for harvest."""
    import time

    from astrid.core.contracts.errors import AstridError
    from astrid.core.foundation.paths import REPO_ROOT
    from astrid.sdk.execution_receipt import NOT_FETCHED, RESET_FAILED, SETTLED

    from . import phase_timing
    from .machine_run import MachineRunCancelled, run_on_machine

    if record.id != "vibecomfy.run":
        raise HostError("only generation runs on a rented machine")
    require_admitted_engine(policy.get("engine"))
    owner, selected = target_context
    provider, job = _admit_machine_job(
        owner, selected, task_data, policy, inputs,
        root=root, task_id=task_id, attempt_id=attempt_id, fence=fence, terminal=terminal,
    )
    journal = None
    if selected.lifecycle == "per_call":
        excluded = (root, REPO_ROOT, *host.pack_roots)
        if selected.paid:
            journal = _PaidCallJournal(job.require_attempt(), approval_ref=policy["approval_ref"],
                                       excluded_roots=excluded)
        else:
            journal = SQLiteMachineAttemptJournal(job.require_attempt(), excluded_roots=excluded)
        machine = selected.for_host(provider, attempt=job.attempt)
    else:
        machine = selected.for_host(
            provider, begin=lambda lease: owner.begin(lease, cancel_signal), done=owner.done,
        )
        defer_cleanup = getattr(machine, "defer_cleanup", None)
        if callable(defer_cleanup):
            # The host publishes the terminal result before the sole reset.
            defer_cleanup(lambda finalize: terminal.update(machine_finalizer=finalize))

    def claimed(handle):
        description = dict(machine.describe(handle))
        if selected.lifecycle == "per_call":
            if description.get("id") != handle:
                raise HostError("machine description differs from the admitted call")
        elif policy.get("machine") is not None:
            # An explicit selector names the machine, never whichever lease a
            # provider would otherwise acquire. A description identifies that
            # machine as machine_id beside its lease id, or as the id itself
            # when it names only the machine (the RunPod pod). A lease on any
            # other machine is released, not run.
            claimed_machine = description.get("machine_id", description.get("id"))
            if claimed_machine != policy["machine"]:
                raise HostError(f"claimed machine {claimed_machine!r} differs from the "
                                f"selected machine {policy['machine']!r}")
        terminal["machine"] = description

    # The registered machine owns its optional failure receipt. The shared
    # execution receipt latches the same facts, so a failed run still records
    # whether its custody was returned or could not be reset for reuse.
    recorder = getattr(machine, "failure_recorder", None)
    failed = recorder(job, lambda: terminal.get("machine"), job.timing) if callable(recorder) else None
    observed: dict[str, str] = {}

    def observe_failure(facts):
        release_failed = bool(facts.get("release_failed")) or facts.get("stage") == "release"
        observed["outcome"] = RESET_FAILED if release_failed else NOT_FETCHED
        if failed is not None:
            failed(facts)

    poll_seconds = float(filesystem.environ.get("ASTRID_MACHINE_POLL_SECONDS") or 5.0)

    def sibling_publication():
        """The receipt of a publication a sibling retry of this attempt reserved, else None."""
        from astrid.core.foundation.hash import canonical_json_digest

        try:
            with journal._transaction(job.attempt) as db:
                row = journal._row(db, job.attempt)
        except Exception:  # noqa: BLE001 - an unreadable or missing row means no sibling publication
            return None
        if row["destination"] is None or row["destination"] == canonical_json_digest(str(output_root)):
            return None
        return row["receipt"] or ""

    # Retries of one attempt run in separate spools. A retry that loses the
    # reservation never fetches or publishes its own result. It reconciles
    # the reserved one, waits (bounded) while a sibling installs it, and
    # stands down once that sibling acknowledged it: then the publication
    # and its Runtime settlement belong to the sibling, not to this host.
    recovery_deadline = time.monotonic() + float(
        filesystem.environ.get("ASTRID_MACHINE_RECOVERY_SECONDS") or 30.0)
    try:
        while True:
            try:
                fetched = run_on_machine(
                    machine, job, destination=output_root, cancelled=cancelled,
                    poll_seconds=poll_seconds, on_claim=claimed, on_failure=observe_failure,
                    journal=journal,
                )
                break
            except (AstridError, OSError, ValueError) as exc:
                if isinstance(exc, MachineRunCancelled) or journal is None:
                    raise
                receipt = sibling_publication()
                if receipt:
                    from .generic_host import HostLeaseLost

                    reason = "a sibling retry of this attempt holds its acknowledged machine publication"
                    terminal.update(recorded=True, status="failed", settled=False, retain_spool=True,
                                    error=HostLeaseLost(reason), disposition="authority_refused")
                    raise HostLeaseLost(reason) from exc
                if receipt is None or time.monotonic() >= recovery_deadline:
                    raise
                time.sleep(min(poll_seconds, 0.25))
    except BaseException:
        # No output was published. Record the shared receipt anyway: it names
        # whether the run was never fetched or its custody could not be reset.
        try:
            terminal["machine"] = {
                **terminal.get("machine", {}),
                "execution_receipt": execution_receipt(
                    task_data, None, outcome=observed.get("outcome", NOT_FETCHED),
                    task_id=task_id, attempt_id=attempt_id,
                ),
            }
        except Exception:  # noqa: BLE001 - a receipt must never mask the job's own error
            _LOGGER.warning("could not record the failed run's execution receipt", exc_info=True)
        raise
    finally:
        # Deferred cleanup may still hold the lease active at publication.
        phase_timing.attach(terminal.get("machine"), job.timing)
    terminal["machine"] = {
        **terminal.get("machine", {}),
        "manifest_sha256": fetched.get("manifest_sha256"),
        "files": sorted(fetched.get("files", {})),
        "process_id": fetched.get("process_id"),
        "execution_receipt": execution_receipt(
            task_data, fetched, outcome=SETTLED, task_id=task_id, attempt_id=attempt_id,
        ),
    }
    if fetched.get("logs_unavailable"):
        terminal["machine"]["logs_unavailable"] = fetched["logs_unavailable"]
    if "not_fetched" in fetched:
        # Every pod file the job left behind, with its inventory digest.
        terminal["machine"]["not_fetched"] = fetched["not_fetched"]
    return SimpleNamespace(
        payload={}, output_root=output_root,
        process_id=fetched.get("process_id"), returncode=fetched.get("returncode"),
    )

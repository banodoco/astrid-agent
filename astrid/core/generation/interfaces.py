"""Phase 1 generation handoffs for F06/F07 and RunPod R03.

These types document existing admission, result and MTS ownership boundaries;
they introduce no wire protocol, task ledger, session manager or provider calls.
RunPod implementations live in the RunPod pack. A prepared target must pass
through its ordinary prepared-task client, never an attached HTTP URL.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Protocol, TypedDict

from astrid.core.generation.targets import TargetRecord, TargetSelection

if TYPE_CHECKING:
    from astrid.core.execution.managed_tool_session import AdmissionToken, SessionBinding
    from astrid.sdk.results import InvocationResult


class InputInventoryRow(TypedDict):
    name: str
    type: str
    default: Any


class ReadinessIssue(TypedDict):
    code: str
    severity: Literal["error", "warning"]
    message: str
    details: dict[str, Any]
    fix_ids: NotRequired[list[str]]


class ReadinessInstruction(TypedDict):
    step: str
    then_argv: list[str]


class ReadinessFix(TypedDict):
    # New setup fixes carry id/who and exactly one action; legacy fields remain.
    id: NotRequired[str]
    who: NotRequired[Literal["agent", "human"]]
    argv: NotRequired[list[str]]
    instruction: NotRequired[ReadinessInstruction]
    placeholders: NotRequired[dict[str, str]]
    scope: Literal["read_only", "managed_write", "user_env", "paid", "attached_target"]
    details: dict[str, Any]


class ReadinessRung(TypedDict):
    rung: Literal["installed", "reachable", "identified", "compatible", "computes", "workflow_ready", "delivered"]
    owner: Literal["existing-install", "environment", "workflow", "delivery"]
    state: Literal["observed", "failed", "unchecked"]
    observation: dict[str, Any] | None
    reason: str | None
    message: str | None


class ReadinessLadder(TypedDict):
    through: Literal["installed", "reachable", "identified", "compatible", "computes", "workflow_ready"]
    rungs: list[ReadinessRung]
    stopped_at: str | None


class ReadinessNextAction(TypedDict):
    who: Literal["person", "agent"]
    step: str
    argv: list[str] | None
    then_argv: list[str] | None
    alternative: dict[str, Any] | None
    choices: list[dict[str, Any]] | None
    requires_consent: NotRequired[Literal["attach_existing"]]


class PublicCountInput(TypedDict):
    name: Literal["max_tokens", "token_count"]
    kind: Literal["nonnegative_integer"]
    value: int


class PublicWorkflowNode(TypedDict):
    index: int
    public_inputs: list[PublicCountInput]


class PublicWorkflowSemantic(TypedDict):
    schema: str
    source_semantic_sha256: str
    node_count: int
    nodes: list[PublicWorkflowNode]


class PublicWorkflowMember(TypedDict):
    name: Literal["workflow.json"]
    sha256: str
    size_bytes: int


class PublicWorkflowBinding(TypedDict):
    kind: Literal["file"]
    members: list[PublicWorkflowMember]
    semantic: PublicWorkflowSemantic


class RequirementsGap(TypedDict):
    code: str
    state: Literal["blocked", "unknown", "timeout", "unapproved"]
    who: Literal["agent", "human"]
    requirement: str | None
    detail: NotRequired[Any]


class RequirementsPlan(TypedDict):
    """The producer's exact returned JSON, not a second Agent plan model."""

    schema: str
    workflow: PublicWorkflowBinding
    target: dict[str, Any]
    target_observed: dict[str, Any]
    inputs: dict[str, Any]
    requirements: list[dict[str, Any]]
    gaps: list[RequirementsGap]
    bytes: dict[str, Any]
    actions: list[dict[str, Any]]
    digest: str


class ReadinessEnvelope(TypedDict):
    entry: dict[str, Any] | None
    target: dict[str, Any] | None
    status: Literal["ready", "ready_with_warnings", "blocked"]
    issues: list[ReadinessIssue]
    fixes: list[ReadinessFix]
    attempt_count: NotRequired[int]
    ladder: NotRequired[ReadinessLadder]
    next_action: NotRequired[ReadinessNextAction | None]
    summary: NotRequired[str]
    plan: NotRequired[RequirementsPlan]
    # Advisory notes that leave the status as it is, e.g. a remote dry run with no claimed machine.
    warnings: NotRequired[list[dict[str, Any]]]


class GenerationErrorEnvelope(ReadinessEnvelope):
    task_id: str | None


class ResultEvidence(TypedDict):
    """The only namespaces in managed-generation-result.v1 evidence.

    Producer owns engine/entry/model/version/build facts; transport owns exact
    Runtime task/attempt/binding, target, admission readiness and release facts.
    Source and effective-settings CAS refs remain in the manifest's inputs.
    Failure/cancel may retain partial evidence; no synthetic attempt is created.
    """

    producer: dict[str, Any]
    transport: dict[str, Any]


class OwnedSessionAdapter(Protocol):
    """Duck-typed MTS hooks. MTS owns tokens, fences and the occupied slot.

    A human endpoint receives prompt-specific cancel only. Uncertain cancel or
    release retains custody; ok:true requires owner-specific release proof.
    Child adapters use the existing JSON pipe, not a second process owner.
    """

    def observe(self, *, binding: SessionBinding) -> Mapping[str, Any]: ...
    def invoke(self, **kwargs: Any) -> Any: ...
    def fence(self, *, reason: str) -> Any: ...
    def cancel(self, *, reason: str) -> Mapping[str, Any]: ...
    def release(self, *, reason: str) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class GenerationAdmission:
    """Local projection of existing Runtime/MTS identities, never a receipt DB."""

    task_id: str
    attempt_id: str | None
    execution_binding: Mapping[str, Any]
    target: TargetRecord
    session_binding: SessionBinding | None = None
    admission_token: AdmissionToken | None = None


@dataclass(frozen=True)
class RunPodPreparationRequest:
    """Validated Comfy work passed to R03 before any paid claim.

    Caller validates source/inputs first. R02/R03 verify fresh paid consent,
    disclosed rate/cap/deadline and exact journal/account/pod/storage identity.
    Rejected reuse must not extend a hold. Preparation preserves human defaults.
    """

    entry: Mapping[str, Any]
    source: Path
    workflow: Path
    inputs: Mapping[str, Any]
    consent: tuple[str, ...]
    max_usd: float | None
    deadline: str | None
    execution_request: Mapping[str, Any] | None = None


class PreparedGeneration(Protocol):
    """Compatible with PreparedWorkerSelection's existing handoff methods."""

    def execution_request(self, supplied: Mapping[str, Any] | None) -> dict[str, Any]: ...
    def bind_client(
        self, client: Any, *, workflow_path: Path, workflow_bundle_path: Path,
        workflow_inputs: Mapping[str, Any],
    ) -> Any: ...


class RunPodGenerationPreparation(Protocol):
    """R03 implementation seam; no provider implementation is supplied here.

    prepare returns exact prepared custody; ordinary invoke_result(wait=False)
    admits once and returns the task. Follow resumes that admission/activation.
    cancel requests exact work cancellation and reports observed_stop honestly;
    uncertainty is fenced and retained, never replayed or declared stopped.
    """

    def prepare(self, request: RunPodPreparationRequest) -> PreparedGeneration: ...
    def cancel(self, *, admission: GenerationAdmission, reason: str) -> Mapping[str, Any]: ...


class GenerationInvocationClient(Protocol):
    def invoke_result(self, capability_id: str, *, kind: str, **kwargs: Any) -> InvocationResult: ...


class GenerationReleaseOwner(Protocol):
    """F07/R04 host bridge admits a release task for its actual bound owner.

    The bridge must refuse ambiguous bindings before mutation, preserve exact
    originating task/attempt correlation and report external residency unchanged
    for human targets. A front-door process never frees an endpoint itself.
    """

    def release_generation(self, *, engine: str, target: str, wait: bool) -> InvocationResult: ...


__all__ = [
    "TargetRecord", "TargetSelection", "InputInventoryRow", "ReadinessIssue",
    "ReadinessInstruction", "ReadinessFix", "ReadinessRung", "ReadinessLadder",
    "ReadinessNextAction", "ReadinessEnvelope", "GenerationErrorEnvelope", "ResultEvidence",
    "OwnedSessionAdapter", "GenerationAdmission", "RunPodPreparationRequest",
    "PreparedGeneration", "RunPodGenerationPreparation", "GenerationInvocationClient",
    "GenerationReleaseOwner",
]

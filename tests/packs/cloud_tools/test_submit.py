"""Plan 133, M3: the SDK adapter runs against intercepted Modal calls.

The real pinned SDK (``modal==1.7.0``) drives a recorded gRPC stand-in; no
credential, network, upload, deployment or spend is real. A "spawn" is a
``FunctionMap`` call; an "upload" is any RPC whose name contains ``Upload``.
"""

import base64
import hashlib
import json
import pickle
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import modal.client
import modal.exception
import modal_proto.api_pb2 as pb
import pytest
from google.protobuf.empty_pb2 import Empty

ROOT = Path(__file__).resolve().parents[3]

from astrid.core.execution import machine_run  # noqa: E402
from astrid.core.execution.machine_attempts import (  # noqa: E402
    MachineAttempt,
    SubmissionUncertain,
    run_per_call,
)
from astrid.core.execution.machine_host import _PaidCallJournal  # noqa: E402
from astrid.core.execution.machine_run import MachineJob, MachineRunError  # noqa: E402
from astrid.packs.cloud_tools import reference_pricing, transport  # noqa: E402
from astrid.packs.cloud_tools.transport import (  # noqa: E402
    CallState,
    ResultFormatError,
    UnknownCallError,
)
from astrid.packs.generation.extensions.points.machine_protocol import MAX_LIFETIME_S  # noqa: E402
from tests.core.generation.test_placement_refused import OfflineApprover  # noqa: E402


def load_machine():
    """The shipped pack's registered ``modal`` contribution, through the real registry."""
    return machine_run.resolve_machine("modal")


# A complete pin: compute for the full run is exactly the approval's 100 micros.
PRICED = {
    "image_id": "im-approved", "usd_micros_per_second": 1, "setup_usd_micros": 0,
    "storage_usd_micros": 0, "transfer_usd_micros": 0, "max_run_seconds": 100,
}
PRICE_KEYS = ("usd_micros_per_second", "setup_usd_micros", "storage_usd_micros", "transfer_usd_micros")
#: This world's pack reference for the same GPU: the pinned card's own prices, so the two operands
#: agree and every transport test here keeps its calibrated 100-micro approval.
REFERENCE_CARD = {name: PRICED[name] for name in PRICE_KEYS}
#: The pack's shipped reference, captured before the ``pin`` fixture mirrors it for this world: a test
#: that wants the real table reads these rather than the module attribute the fixture replaced.
PACK_REFERENCE_CARDS = {gpu: dict(card) for gpu, card in reference_pricing.PRICE_CARDS.items()}
PACK_MAX_RUN_SECONDS = reference_pricing.MAX_RUN_SECONDS
#: The lookups every submission makes: the pinned function, its image and the approved cache volume.
LOOKUPS = ["FunctionGet", "FunctionGetById", "VolumeGetOrCreate"]
#: The public reads that resolve the deployed function's own limits (M6), after the lookups.
LIMIT_READS = ["FunctionGetById", "FunctionGetSchedulingParams"]
#: The host's paid-call boundary: the driver crosses it once, immediately before the provider.
PAID_BOUNDARY = lambda: None  # noqa: E731
#: The widest argument the deployed stand-in accepts inline (1 GiB); see ``Stub._handle_metadata``.
MAX_INLINE_OBJECT_BYTES = 1 << 30


class Stub:
    """Async stand-in for the SDK's gRPC stub; records every RPC by name."""

    def __init__(self):
        self.calls = []
        self.image_id = "im-approved"
        self.gpu = "L40S"  # the pinned GPU; a test sets another value or None to refuse the deployment
        # The deployed function's own limits (M6), as a compliant deployment states them.
        self.timeout_secs = 100  # timeout: the provider-side deadline of a call
        self.min_containers = 0
        self.max_containers = 1
        self.retries = 0
        self.scaledown_window = 60
        self.deployment = True
        self.cache = True
        self.lose_inputs = False
        self.state = "running"  # running | succeeded | failed | unknown
        self.result = None
        self.on_map = None

    @property
    def spawns(self):
        return self.calls.count("FunctionMap")

    @property
    def uploads(self):
        return [name for name in self.calls if "Upload" in name]

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        async def rpc(request, **_):
            self.calls.append(name)
            return getattr(self, f"_{name}")(request)

        return rpc

    def _FunctionGet(self, _request):
        if not self.deployment:
            raise modal.exception.NotFoundError("Lookup failed for Function")
        scaler = pb.AutoscalerSettings(min_containers=self.min_containers, max_containers=self.max_containers,
                                       scaledown_window=self.scaledown_window)
        return pb.FunctionGetResponse(
            function_id="fu-1", handle_metadata=self._handle_metadata(),
            function=pb.FunctionData(ranked_functions=[pb.FunctionData.RankedFunction(function=self._function())],
                                     timeout_secs=self.timeout_secs, autoscaler_settings=scaler))

    def _handle_metadata(self):
        """The deployment's own handle metadata, as a real control plane states it.

        ``MAX_INLINE_OBJECT_BYTES`` is the one limit an offline stand-in must state for itself:
        the SDK uploads an argument over ``max_object_size_bytes`` — or, for the async ``spawn``
        this deployment's CPU check uses, over the far narrower ``max_async_object_size_bytes``
        (8 KiB) — to a blob and then PUTs it to a provider URL, which no stand-in can serve. A
        deployment that declares a limit wider than every job this suite ships keeps every spawn
        on the inline path, where the payload arrives with ``FunctionPutInputs`` exactly as the
        worker's envelope.
        """
        return pb.FunctionHandleMetadata(
            app_id="ap-1", max_object_size_bytes=MAX_INLINE_OBJECT_BYTES,
            max_async_object_size_bytes=MAX_INLINE_OBJECT_BYTES)

    def _function(self):
        """The deployed function: its image, its one GPU request and the retries it would repeat."""
        function = pb.Function(image_id=self.image_id)
        if self.gpu:
            function.resources.gpu_config.gpu_type = self.gpu
            function.resources.gpu_config.count = 1
        if self.retries:
            function.retry_policy.retries = self.retries
        return function

    def _FunctionGetById(self, _request):
        return pb.FunctionGetByIdResponse(function=pb.FunctionData(ranked_functions=[
            pb.FunctionData.RankedFunction(function=self._function())],
            timeout_secs=self.timeout_secs))

    def _FunctionGetSchedulingParams(self, _request):
        # ``Function.autoscaler.settings()``: the container counts and the scaledown window, as
        # the operator set them. Modal reports a setting nobody set as unset, and a zero
        # ``max_containers`` is read back as None.
        return pb.FunctionGetSchedulingParamsResponse(
            autoscaler_configuration=pb.AutoscalerConfiguration(
                settings=pb.AutoscalerSettings(min_containers=self.min_containers,
                                               max_containers=self.max_containers,
                                               scaledown_window=self.scaledown_window)))

    def _VolumeGetOrCreate(self, _request):
        if not self.cache:
            raise modal.exception.NotFoundError("Lookup failed for Volume")
        return pb.VolumeGetOrCreateResponse(volume_id="vo-1")

    def _FunctionMap(self, request):
        if self.on_map is not None:
            self.on_map()
        return pb.FunctionMapResponse(function_call_id="fc-1")

    def _FunctionPutInputs(self, _request):
        if self.lose_inputs:
            raise modal.exception.ConnectionError("lost")
        return pb.FunctionPutInputsResponse(inputs=[pb.FunctionPutInputsResponseItem()])

    def _FunctionGetOutputs(self, _request):
        if self.state in ("running", "unknown"):
            if self.state == "unknown":
                raise modal.exception.NotFoundError("Lookup failed for FunctionCall")
            return pb.FunctionGetOutputsResponse(num_unfinished_inputs=1)
        item = pb.FunctionGetOutputsItem()
        if self.state == "failed":
            item.result.status = pb.GenericResult.GENERIC_STATUS_FAILURE
        else:
            item.result.status = pb.GenericResult.GENERIC_STATUS_SUCCESS
            item.result.data = pickle.dumps(self.result, protocol=4)
            item.data_format = pb.DATA_FORMAT_PICKLE
        return pb.FunctionGetOutputsResponse(outputs=[item])

    def _FunctionCallCancel(self, _request):
        return Empty()


@pytest.fixture
def stub(monkeypatch):
    stand_in = Stub()
    client = modal.client._Client("https://fake.invalid", pb.CLIENT_TYPE_CLIENT, ("id", "secret"))
    client._control_plane_stub = stand_in
    client.close = lambda: None  # the SDK's close is synchronous; this raw client's is not
    monkeypatch.setattr(
        modal.client.Client, "from_credentials", classmethod(lambda cls, token_id, token_secret: client))
    return stand_in


@pytest.fixture
def pin(monkeypatch):
    """The registry loads the entry as its own module; pin that copy's deployment record and price world.

    The spend boundary prices a call from the pin's card beside the pack's own reference, so this
    world pins both: the reference is the same GPU's card at the same prices.
    """
    entry = load_machine()
    module = sys.modules[type(entry._entry).__module__]
    monkeypatch.setattr(module, "DEPLOYMENT", {**module.DEPLOYMENT, **PRICED})
    monkeypatch.setattr(module.reference_pricing, "PRICE_CARDS", {"L40S": REFERENCE_CARD})
    monkeypatch.setattr(module.reference_pricing, "MAX_RUN_SECONDS", PRICED["max_run_seconds"])
    return module


@pytest.fixture
def setup(tmp_path, monkeypatch, stub, pin):
    """An admitted attempt with a current host approval, bound to the registered machine."""
    approver = OfflineApprover(tmp_path, monkeypatch)
    selected = load_machine()
    owner = selected.binding(
        pack_roots=(), holds={}, environ={},
        credentials=lambda name: {"MODAL_TOKEN_ID": "id", "MODAL_TOKEN_SECRET": "secret"}.get(name))
    attempt = MachineAttempt(
        account_id="account", project_id="project", provider_binding=owner.provider_account_ref,
        task_id="t", attempt_id="a", approval_sha256="a" * 64, fence=7)
    reference = approver.issue(provider_binding=attempt.provider_binding)
    policy = {"kind": "modal", "engine": "comfyui", "machine_ref": "cloud_tools.modal",
              "pack_digest": "d" * 64, "lifecycle": "per_call", "paid": True, "approval_ref": reference,
              "max_lifetime_s": PRICED["max_run_seconds"]}
    job = MachineJob(entry="vibecomfy.run", mode="t2i", policy=policy, inputs={},
                     invocation_id="i", task_id="t", attempt_id="a", scratch=tmp_path / "scratch",
                     progress_path=tmp_path / "progress.json", attempt=attempt,
                     requirements={"engine": "comfyui"}, input_identity={})
    # Runtime admits the attempt against the digest of the worker's request document.
    request = MachineJob.worker_digest({
        "entry": job.entry, "mode": job.mode, "align": job.align, "policy": job.policy,
        "requirements": job.requirements, "files": job.input_identity, "code_approvals": job.code_approvals,
        "execution": {k: v for k, v in job.inputs.items() if k not in job.files}})
    attempt = replace(attempt, approval_sha256=request)
    job = replace(job, attempt=attempt)
    host = selected.for_host(owner, attempt=attempt)
    journal = _PaidCallJournal(attempt, approval_ref=reference, excluded_roots=(job.scratch,))
    return SimpleNamespace(attempt=attempt, job=job, policy=policy, host=host, owner=owner,
                           journal=journal, approver=approver, selected=selected, pin=pin)


def run(s, **overrides):
    options = dict(journal=s.journal, destination=s.job.scratch / "outputs", cancelled=lambda: False,
                   poll_seconds=0.01, sleep=lambda seconds: None, on_claim=None, on_failure=None)
    return run_per_call(s.host, s.job, **{**options, **overrides})


def test_modal_is_the_pack_s_registered_paid_per_call_machine():
    selected = load_machine()
    assert selected.contribution.id == "cloud_tools.modal"
    assert selected.contribution.pack == "cloud_tools"
    assert selected.contribution.path == ROOT / "astrid/packs/cloud_tools/extensions/generation.machine/modal.yaml"
    assert (selected.lifecycle, selected.paid) == ("per_call", True)


def test_registered_policy_refuses_lease_options_and_unapproved_policies(pin):
    selected = load_machine()
    base = {"kind": "modal", "engine": "comfyui", MAX_LIFETIME_S: 100}
    assert selected.validate_policy(base) is None
    for extra in ({"machine": "any"}, {"lease": "warm"}, {"lifecycle": "retained"}, {"paid": False},
                  {"engine": "other"}, {"approval_ref": "not-a-digest"},
                  {"max_lifetime_s": None}, {"max_lifetime_s": 0}, {"max_lifetime_s": True}):
        with pytest.raises(Exception) as caught:
            selected.validate_policy({**base, **extra})
        assert not isinstance(caught.value, AssertionError)


def test_intent_is_journaled_before_the_spawn_and_the_attempt_maps_to_the_call_id(setup, stub):
    s = setup
    seen = []

    def at_spawn():
        with s.journal._transaction(s.attempt) as db:
            seen.append(dict(s.journal._row(db, s.attempt)))
        assert s.journal.call_id(s.attempt) is None

    stub.on_map = at_spawn

    class Claimed(Exception):
        pass

    def claim(_call_id):
        raise Claimed

    with pytest.raises(Claimed):
        run(s, on_claim=claim)
    assert [row["call_id"] for row in seen] == [None]
    assert (seen[0]["identity"], seen[0]["fence"]) == (s.attempt.idempotency_key, s.attempt.fence)
    assert s.journal.call_id(s.attempt) == "fc-1"
    # The deployed function's own limits are read through the public API: one more look at the
    # function, then its scheduling parameters. No app lookup.
    assert stub.calls[:7] == [*LOOKUPS, *LIMIT_READS, "FunctionMap", "FunctionPutInputs"]
    assert stub.spawns == 1 and stub.uploads == []


@pytest.mark.parametrize("case, refusal", [
    ("unknown_price", "UnknownPriceError"),
    ("missing_consent", "ConsentMissingError"),
    ("stale_approval", "ApprovalStaleError"),
    ("expired_approval", "ApprovalStaleError"),
    ("mismatched_image", transport.ImageMismatchError),
    ("missing_deployment", transport.DeploymentMissingError),
    ("missing_pinned_image", transport.DeploymentMissingError),
    ("missing_approved_cache", transport.CacheMissingError),
    ("overage_setup", "CostOverageError"),
    ("overage_storage", "CostOverageError"),
    ("overage_transfer", "CostOverageError"),
])
def test_refuses_before_any_upload_or_spawn(setup, stub, monkeypatch, case, refusal):
    s = setup
    refusal = getattr(s.pin, refusal) if isinstance(refusal, str) else refusal
    pin = {**s.pin.DEPLOYMENT, **PRICED}
    if case == "unknown_price":
        pin = {**pin, **dict.fromkeys(PRICE_KEYS)}
    elif case == "missing_consent":
        s.policy.pop("approval_ref")
    elif case == "stale_approval":  # the approval on disk no longer matches its reference
        reference = s.policy["approval_ref"]
        record = json.loads((s.approver.directory / f"{reference}.approval.json").read_text())
        s.approver.write(f"{reference}.approval.json", {**record, "max_usd_micros": 1})
    elif case == "expired_approval":
        s.approver.now += 61
    elif case == "mismatched_image":
        stub.image_id = "im-other"
    elif case == "missing_deployment":
        stub.deployment = False
    elif case == "missing_pinned_image":
        pin = {**pin, "image_id": None}
    elif case == "missing_approved_cache":
        stub.cache = False
    else:  # compute alone fits the approved 100 micros; this component breaks the ceiling
        pin = {**pin, case.removeprefix("overage_") + "_usd_micros": 1}
    monkeypatch.setattr(s.pin, "DEPLOYMENT", pin)
    with pytest.raises(refusal):
        s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    assert stub.spawns == 0 and stub.uploads == []


def test_lost_spawn_acknowledgement_is_never_resubmitted(setup, stub):
    s = setup
    stub.lose_inputs = True
    with pytest.raises(SubmissionUncertain):
        run(s)
    assert stub.spawns == 1 and s.journal.call_id(s.attempt) is None
    stub.lose_inputs = False
    with pytest.raises(SubmissionUncertain, match="uncertain"):
        run(s)
    assert stub.spawns == 1 and s.journal.call_id(s.attempt) is None


def test_poll_cancel_and_fetch_map_sdk_states(setup, stub, tmp_path):
    s = setup
    sdk = s.owner.transport()
    assert sdk.status("fc-1").state is CallState.RUNNING
    assert s.host.poll("fc-1") == {"id": "fc-1", "state": "running"}
    stub.state = "unknown"
    with pytest.raises(UnknownCallError):
        sdk.status("fc-1")
    stub.state = "running"
    s.host.cancel("fc-1")  # the host protocol raises unless the driver confirms with True
    assert "FunctionCallCancel" in stub.calls and sdk.cancel("fc-1").state is CallState.CANCELLED
    stub.state = "failed"
    assert sdk.status("fc-1").state is CallState.FAILED
    with pytest.raises(MachineRunError, match="failed"):
        s.host.poll("fc-1")
    stub.state = "succeeded"
    stub.result = {"not": "bytes"}
    with pytest.raises(ResultFormatError):
        s.host.fetch("fc-1", tmp_path / "unused")
    assert stub.uploads == []


def test_fetch_writes_the_manifest_and_hash_verified_outputs(setup, stub, tmp_path):
    s = setup
    content = b"clip"
    manifest = {"outputs": [{"path": "clip.mp4", "content_hash": "sha256:" + hashlib.sha256(content).hexdigest(),
                             "bytes": 4}]}
    stub.state = "succeeded"
    document = {"schema": s.pin.RESULT_SCHEMA, "manifest": manifest, "process_id": 4242, "returncode": 0,
                "outputs": [{"path": "clip.mp4", "content_b64": base64.b64encode(content).decode()}]}
    stub.result = json.dumps(document).encode("utf-8")
    destination = tmp_path / "staging"
    destination.mkdir()
    fetched = s.host.fetch("fc-1", destination)
    assert (fetched["process_id"], fetched["returncode"], fetched["id"]) == (4242, 0, "fc-1")
    assert (destination / "clip.mp4").read_bytes() == content
    assert json.loads((destination / "manifest.json").read_text()) == manifest
    assert fetched["manifest_sha256"] == hashlib.sha256((destination / "manifest.json").read_bytes()).hexdigest()
    document["outputs"][0]["content_b64"] = base64.b64encode(b"evil").decode()
    stub.result = json.dumps(document).encode("utf-8")
    (tmp_path / "other").mkdir()
    with pytest.raises(MachineRunError, match="differs from its manifest"):
        s.host.fetch("fc-1", tmp_path / "other")


def test_missing_sdk_and_credentials_are_reported(setup, monkeypatch):
    s = setup
    monkeypatch.setitem(sys.modules, "modal", None)
    with pytest.raises(transport.SdkUnavailableError):
        s.owner.transport().resolve()
    monkeypatch.undo()
    with pytest.raises(ValueError, match="MODAL_TOKEN_ID"):
        s.selected.binding(pack_roots=(), holds={}, environ={}, credentials=lambda name: None)
    # A source that names only one half never has the other completed from somewhere else: the
    # binding refuses the pair outright, so no paid call is ever attempted against a mixed account.
    with pytest.raises(ValueError, match="MODAL_TOKEN_SECRET"):
        s.selected.binding(pack_roots=(), holds={}, environ={},
                           credentials=lambda name: "id" if name == "MODAL_TOKEN_ID" else None)
    with pytest.raises(ValueError, match="MODAL_TOKEN_ID"):
        s.selected.binding(pack_roots=(), holds={}, environ={},
                           credentials=lambda name: "secret" if name == "MODAL_TOKEN_SECRET" else "")
    whole = s.selected.binding(pack_roots=(), holds={}, environ={},
                               credentials=lambda name: "id" if name == "MODAL_TOKEN_ID" else "secret")
    assert whole.get(kind="modal", engine="comfyui", preferences={}, job=None) is whole
    assert whole.provider_account_ref == transport.provider_account_ref("id")


def test_the_shipped_unpinned_deployment_refuses_and_names_the_missing_pin():
    """No default image or prices ship: the unpinned record refuses, naming the deployment pin."""
    entry = load_machine()
    module = sys.modules[type(entry._entry).__module__]
    assert module.DEPLOYMENT["image_id"] is None
    assert all(module.DEPLOYMENT[key] is None for key in (
        "usd_micros_per_second", "setup_usd_micros", "storage_usd_micros", "transfer_usd_micros"))
    with pytest.raises(module.UnknownPriceError, match="modal deployment pin has no complete price card"):
        module.conservative_ceiling(module.DEPLOYMENT)


# -- the spend boundary prices the call from the pack's own reference (Plan 146 RS1.1) --------------


def test_a_zeroed_registry_card_cannot_lower_the_enforced_ceiling(setup, stub, monkeypatch):
    """RS1.1: the admitted paid path enforces ``max(pinned, reference)``, so an edited card cannot slip.

    The pin's card is zeroed — an agent wrote it under the runtime data root — while the approval
    covers less than the pack's own reference for the same GPU. Without the reference the call would
    fit the approval and run; with it the call is refused above the approved maximum before any
    upload or spawn, and the same call passes once the approval covers the reference.
    """
    s = setup
    module = s.pin
    # The pack's shipped table: what production reads, not this world's mirrored reference.
    monkeypatch.setattr(module.reference_pricing, "PRICE_CARDS", PACK_REFERENCE_CARDS)
    monkeypatch.setattr(module.reference_pricing, "MAX_RUN_SECONDS", PACK_MAX_RUN_SECONDS)
    monkeypatch.setattr(module, "DEPLOYMENT", {**module.DEPLOYMENT, **dict.fromkeys(PRICE_KEYS, 0)})

    reference = module.deployment_pricing(module.DEPLOYMENT)
    assert reference["priced"] is True
    approved = s.approver.issue()  # 100 micros, well under the pack's reference for this GPU
    monkeypatch.setitem(s.policy, "approval_ref", approved)
    with pytest.raises(module.CostOverageError, match="above the approved 100"):
        s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    assert stub.spawns == 0 and stub.uploads == []

    covered = s.approver.issue(max_usd_micros=reference["conservative_ceiling_usd_micros"])
    monkeypatch.setitem(s.policy, "approval_ref", covered)
    assert s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY) == "fc-1"
    assert stub.spawns == 1

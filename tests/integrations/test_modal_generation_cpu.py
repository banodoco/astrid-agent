"""Ordinary H3 generation through the Modal machine (Plan 133 M5).

The real pinned Modal SDK spawns onto a recorded gRPC stand-in (no
credential, network, deployment or spend is real); the generic per-call
host journals, submits, polls and imports exactly as for any machine;
and the stand-in hands each spawned payload to the shipped worker
(``modal_worker.stage_job`` / ``result_document``), deletes the producer
staging, and only then lets the host fetch — so the host imports solely
the manifest-listed bytes the worker returned, verified against the
manifest, once.

The H3 job ships the approved tiny request fixture
``tests/fixtures/h3_cpu/request.v2.json`` (pinned by digest below) as its
``source`` input and a tiny real ``source_video``; the CPU preflight
checks the shipped graph against the pinned RunPod object-info closure
fixture. RunPod's own machine path is proven by the companion file in
the same focused run, ``test_remote_machine_cpu.py``.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import json
import pickle
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import modal.client
import modal_proto.api_pb2 as pb
import pytest

from astrid.core.execution.machine_attempts import _verified_files, run_per_call
from astrid.core.execution.machine_host import SQLiteMachineAttemptJournal, _PaidCallJournal
from astrid.core.execution.machine_run import MachineAttempt, MachineJob, MachineRunError
from astrid.packs.cloud_tools import modal_worker
from tests.core.generation.test_placement_refused import OfflineApprover
from tests.packs.cloud_tools.test_modal_worker import GpuStub
from tests.packs.cloud_tools.test_submit import PRICED, load_machine, pin, run  # noqa: F401  (pin fixture)

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[2]
H3_REQUEST = REPO / "tests/fixtures/h3_cpu/request.v2.json"
#: The approved tiny H3 request fixture, pinned by the digest of its exact bytes.
H3_REQUEST_SHA256 = "97cc2eef68e7b38c85d849847d5a0acc3fc5feae7dd139429a05f0f3a892f92f"
CLOSURE = REPO / "tests/fixtures/h3_cpu/object_info_h3_runpod_graph_closure.json"
CLOSURE_SHA256 = "dcb0bc876df8d9e9ee173497bc1cbb3a148353de52cab54070da576ec6537623"
CLOSURE_PROVENANCE = REPO / "tests/fixtures/h3_cpu/object_info_h3_runpod_graph_closure.provenance.json"
#: The filtered object-info digest the closure's provenance pins (for Plan 34).
CLOSURE_FILTERED_SHA256 = "af9271339890a3dcc36f1068a51eadb4f5a3ccb67652e7ec63c3ec41926b0e55"
OUTPUT_NAME = "artifacts/h3-output.mp4"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tiny_mp4(path: Path, *, size: str, color: str) -> bytes:
    """A tiny real video file, so delivery and manifest checks probe real bytes."""
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"color=c={color}:s={size}:r=24:d=1", "-pix_fmt", "yuv420p", str(path),
    ], check=True, timeout=60)
    return path.read_bytes()


def _closure_object_info() -> dict:
    return json.loads(CLOSURE.read_text(encoding="utf-8"))


def _spawned_payload(request) -> bytes:
    """The job payload bytes the SDK carried in this ``FunctionPutInputs`` request.

    Decoded with the SDK's own input deserializer, in whatever format the
    spawn negotiated. The pinned job payload is far below the SDK's
    blob-upload threshold, so it always travels inline in ``args``.
    """
    from modal._serialization import deserialize_data_format

    for item in request.inputs:
        spawned = item.input
        if spawned.args_blob_id:
            raise AssertionError("spawned payload went to blob storage; the stand-in holds no blobs")
        if not spawned.args:
            continue
        args, kwargs = deserialize_data_format(spawned.args, spawned.data_format, None)
        payload = args[0] if args else kwargs["payload"]
        envelope = json.loads(payload)
        assert envelope.get("schema") == modal_worker.PAYLOAD_SCHEMA, envelope.get("schema")
        return bytes(payload)
    raise AssertionError("no spawned job payload in FunctionPutInputs request")


class HostLost(BaseException):
    """The host process died where the test says it did."""


class H3WorkerStub(GpuStub):
    """Modal's control plane, answering spawns with the shipped worker itself.

    A spawn of ``check_job`` runs the shipped CPU preflight
    (``modal_worker.check_report``) against the pinned object-info
    closure. A spawn of ``run_job`` runs ``stage_job`` — which refuses
    any byte differing from an admitted digest — writes the tiny H3
    output plus undeclared files into the producer spool, bundles the
    result with ``result_document`` (manifest-listed outputs only) and
    deletes the staging tree, all before the host ever fetches.
    """

    def __init__(self, worker_root: Path, source_bytes: bytes, output_bytes: bytes):
        super().__init__()
        self.worker_root = Path(worker_root)
        self.source_bytes = source_bytes
        self.output_bytes = output_bytes
        self.payloads: list[bytes] = []
        self.results: dict[str, object] = {}  # function id -> result bytes or the worker's exception
        self.staged_jobs: list[dict] = []
        self.check_reports: list[dict] = []
        self.manifest: dict | None = None
        self.tamper_input = False
        self.tamper_output = False

    def _FunctionPutInputs(self, request):
        payload = _spawned_payload(request)
        function_id = self.maps[-1]
        self.payloads.append(payload)
        try:
            self.results[function_id] = self._execute(function_id, payload)
        except Exception as exc:  # noqa: BLE001 - the worker's failure surfaces as the call's failure
            self.results[function_id] = exc
        return pb.FunctionPutInputsResponse(inputs=[pb.FunctionPutInputsResponseItem()])

    def _execute(self, function_id: str, payload: bytes) -> bytes:
        if function_id == "fu-check":
            empty = self.worker_root.parent / "empty-models"
            empty.mkdir(parents=True, exist_ok=True)
            report = modal_worker.check_report(
                payload, object_info=_closure_object_info(), models_root=empty)
            self.check_reports.append(report)
            return json.dumps(report).encode("utf-8")
        if self.tamper_input:
            envelope = json.loads(payload)
            remote = next(name for name in envelope["files"] if name.endswith("source_video.mp4"))
            envelope["files"][remote] = base64.b64encode(b"tampered source").decode("ascii")
            payload = json.dumps(envelope, sort_keys=True).encode("utf-8")
        staged = modal_worker.stage_job(payload, self.worker_root)
        self.staged_jobs.append(staged["job"])
        out = staged["out"]
        (out / "artifacts").mkdir(parents=True)
        (out / OUTPUT_NAME).write_bytes(self.output_bytes)
        (out / "logs").mkdir()
        (out / "logs" / "engine.log").write_text("not a declared output")
        (out / "artifacts" / "undeclared.bin").write_bytes(b"never fetched")
        from astrid.core._shared.result_manifest import build_manifest, write_manifest

        self.manifest = write_manifest(out / "manifest.json", build_manifest(
            kind="vibecomfy.run", inputs={},
            outputs=[{"path": OUTPUT_NAME, "name": "vibecomfy_run", "ordinal": 0, "role": "result",
                      "is_primary": True, "media_type": "video/mp4"}],
            created="2026-12-13T00:00:00Z", schema_version=2, warnings=[],
            task_id="t", attempt_id="a"))
        document = modal_worker.result_document(out, process_id=4242, returncode=0)
        # The producer staging is gone before the host fetches: only the
        # returned manifest-listed bytes can be imported now.
        shutil.rmtree(self.worker_root)
        if self.tamper_output:
            document["outputs"][0]["content_b64"] = base64.b64encode(b"tampered output").decode("ascii")
        return json.dumps(document).encode("utf-8")

    def _FunctionGetOutputs(self, request):
        result = self.results.get(self.maps[-1]) if self.maps else None
        if isinstance(result, Exception):
            item = pb.FunctionGetOutputsItem()
            item.result.status = pb.GenericResult.GENERIC_STATUS_FAILURE
            item.result.data = pickle.dumps(result, protocol=4)
            item.data_format = pb.DATA_FORMAT_PICKLE
            return pb.FunctionGetOutputsResponse(outputs=[item])
        if isinstance(result, bytes):
            item = pb.FunctionGetOutputsItem()
            item.result.status = pb.GenericResult.GENERIC_STATUS_SUCCESS
            item.result.data = pickle.dumps(result, protocol=4)
            item.data_format = pb.DATA_FORMAT_PICKLE
            return pb.FunctionGetOutputsResponse(outputs=[item])
        return super()._FunctionGetOutputs(request)


@pytest.fixture
def stub(monkeypatch, tmp_path):
    stand_in = H3WorkerStub(
        worker_root=tmp_path / "worker-home",
        source_bytes=_tiny_mp4(tmp_path / "source-input.mp4", size="64x64", color="blue"),
        output_bytes=_tiny_mp4(tmp_path / "h3-output-input.mp4", size="32x32", color="red"),
    )
    client = modal.client._Client("https://fake.invalid", pb.CLIENT_TYPE_CLIENT, ("id", "secret"))
    client._control_plane_stub = stand_in
    client.close = lambda: None  # the SDK's close is synchronous; this raw client's is not
    monkeypatch.setattr(
        modal.client.Client, "from_credentials", classmethod(lambda cls, token_id, token_secret: client))
    return stand_in


@pytest.fixture
def h3_setup(tmp_path, monkeypatch, stub, pin):  # noqa: F811 - stub/pin fixtures
    """An admitted H3 attempt bound to the registered modal machine, as the host admits it."""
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
    source_video = tmp_path / "source.mp4"
    source_video.write_bytes(stub.source_bytes)
    job = MachineJob(
        entry="h3", mode=None, policy=policy,
        inputs={"source_video": str(source_video), "source": str(H3_REQUEST), "workflow_inputs": "{}"},
        invocation_id="i", task_id="t", attempt_id="a", scratch=tmp_path / "scratch",
        progress_path=tmp_path / "progress.json", attempt=attempt,
        requirements={"engine": "comfyui"},
        input_identity={"source_video": _sha256(stub.source_bytes), "source": H3_REQUEST_SHA256})
    # Runtime admits the attempt against the digest of the worker's request document.
    request = MachineJob.worker_digest({
        "entry": job.entry, "mode": job.mode, "align": job.align, "policy": job.policy,
        "requirements": job.requirements, "files": job.input_identity, "code_approvals": job.code_approvals,
        "execution": {k: v for k, v in job.inputs.items() if k not in job.files}})
    attempt = replace(attempt, approval_sha256=request)
    job = replace(job, attempt=attempt)
    job.scratch.mkdir(parents=True, exist_ok=True)
    host = selected.for_host(owner, attempt=attempt)
    journal = _PaidCallJournal(attempt, approval_ref=reference, excluded_roots=(job.scratch,))
    return SimpleNamespace(attempt=attempt, job=job, policy=policy, host=host, owner=owner,
                           journal=journal, approver=approver, selected=selected, pin=pin,
                           output=job.scratch / "outputs")


def _receipt(s) -> object:
    with s.journal._transaction(s.attempt) as db:
        return s.journal._row(db, s.attempt)["receipt"]


def _destination_files(destination: Path) -> set[str]:
    if not destination.exists():
        return set()
    return {path.relative_to(destination).as_posix() for path in destination.rglob("*") if path.is_file()}


def test_the_approved_h3_fixtures_are_pinned_by_digest_for_plan_34():
    """The tiny request and the object-info closure the preflight reads, by digest."""
    assert _sha256(H3_REQUEST.read_bytes()) == H3_REQUEST_SHA256
    assert _sha256(CLOSURE.read_bytes()) == CLOSURE_SHA256
    provenance = json.loads(CLOSURE_PROVENANCE.read_text(encoding="utf-8"))
    assert provenance["filtered_object_info_sha256"] == CLOSURE_FILTERED_SHA256
    assert provenance["required_class_count"] == len(_closure_object_info()) == 18


def test_ordinary_h3_path_imports_valid_media_once_from_the_result_document(h3_setup, stub):
    s = h3_setup
    result = run(s)

    assert (result["process_id"], result["returncode"]) == (4242, 0)
    assert s.journal.call_id(s.attempt) == "fc-1"
    # One intercepted spawn per function: the CPU preflight, then the GPU job.
    assert stub.maps == ["fu-check", "fu-job"]
    assert [json.loads(payload)["job"]["entry"] for payload in stub.payloads] == ["h3", "h3"]
    assert stub.check_reports == [
        {"schema": modal_worker.CHECK_SCHEMA, "checked": True, "problems": []}]

    # The shipped worker staged the H3 job by admitted digest and refused nothing.
    staged = stub.staged_jobs[0]
    assert staged["entry"] == "h3"
    digests = staged["admission"]["file_sha256"]
    assert digests[modal_worker.JOB_ROOT + "/in/source.v2.json"] == H3_REQUEST_SHA256
    assert digests[modal_worker.JOB_ROOT + "/in/source_video.mp4"] == _sha256(stub.source_bytes)
    # Producer staging was deleted before the host fetched.
    assert not stub.worker_root.exists()

    # The normal verified import: only manifest-listed bytes, digests checked.
    files = _verified_files(s.output, result["manifest_sha256"], s.attempt)
    assert result["files"] == {name: str(s.output / name) for name in files}
    assert _destination_files(s.output) == {"manifest.json", OUTPUT_NAME}
    imported = (s.output / OUTPUT_NAME).read_bytes()
    assert imported == stub.output_bytes
    manifest = json.loads((s.output / "manifest.json").read_text(encoding="utf-8"))
    assert manifest == stub.manifest
    assert manifest["outputs"][0]["content_hash"] == "sha256:" + _sha256(imported)
    assert manifest["outputs"][0]["bytes"] == len(imported)
    # The provider/result digest the publication is recorded under.
    assert result["manifest_sha256"] == _sha256((s.output / "manifest.json").read_bytes())
    assert _receipt(s)


def test_h3_input_digest_mismatch_refuses_in_the_worker_and_never_falls_back(h3_setup, stub):
    s = h3_setup
    stub.tamper_input = True
    with pytest.raises(MachineRunError, match="admitted digest"):
        run(s)
    # The preflight passed, the worker refused the tampered source, and no
    # second spawn (on Modal or anywhere else) followed the refusal.
    assert stub.maps == ["fu-check", "fu-job"]
    assert _destination_files(s.output) == set() and _receipt(s) is None
    with pytest.raises(MachineRunError, match="admitted digest"):
        run(s)
    assert stub.maps == ["fu-check", "fu-job"]


def test_h3_output_digest_mismatch_publishes_nothing_and_never_falls_back(h3_setup, stub):
    s = h3_setup
    stub.tamper_output = True
    with pytest.raises(MachineRunError, match="differs from its manifest"):
        run(s)
    assert stub.maps == ["fu-check", "fu-job"]
    assert _destination_files(s.output) == set() and _receipt(s) is None
    with pytest.raises(MachineRunError, match="differs from its manifest"):
        run(s)
    assert stub.maps == ["fu-check", "fu-job"]


def test_restart_after_the_durable_call_id_reattaches_and_imports_once(
        h3_setup, stub, monkeypatch):
    s = h3_setup
    publications: list[Path] = []
    rename = Path.rename

    def publishing(path, destination):
        if Path(destination) == s.output:
            publications.append(destination)
        return rename(path, destination)

    monkeypatch.setattr(Path, "rename", publishing)
    target, original = SQLiteMachineAttemptJournal, SQLiteMachineAttemptJournal.commit_call_id

    @functools.wraps(original)
    def died(*args, **kwargs):
        original(*args, **kwargs)
        raise HostLost

    with monkeypatch.context() as patch:
        patch.setattr(target, "commit_call_id", died)
        with pytest.raises(HostLost):
            run(s)
    assert s.journal.call_id(s.attempt) == "fc-1" and publications == []

    def restart():
        host = s.selected.for_host(s.owner, attempt=s.attempt)
        journal = _PaidCallJournal(s.attempt, approval_ref=s.policy["approval_ref"],
                                   excluded_roots=(s.job.scratch,))
        return run_per_call(host, s.job, journal=journal, destination=s.output,
                            cancelled=lambda: False, poll_seconds=0.01,
                            sleep=lambda seconds: None, on_claim=None, on_failure=None)

    result = restart()
    assert (result["process_id"], result["returncode"]) == (4242, 0)
    # One intercepted spawn of each function across the restart, one verified import.
    assert stub.maps == ["fu-check", "fu-job"] and publications == [s.output]
    files = _verified_files(s.output, result["manifest_sha256"], s.attempt)
    assert result["files"] == {name: str(s.output / name) for name in files}
    assert (s.output / OUTPUT_NAME).read_bytes() == stub.output_bytes
    assert not stub.worker_root.exists()

    # The publication is durable: another restart imports nothing again.
    assert restart()["files"] == result["files"]
    assert stub.maps == ["fu-check", "fu-job"] and publications == [s.output]

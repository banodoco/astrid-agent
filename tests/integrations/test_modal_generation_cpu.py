"""Ordinary H3 generation through the Modal machine (Plan 133 M5).

The approved offline H3 request fixture is embedded below byte for byte
(128 UTF-8 bytes, no trailing newline, pinned by digest). The ordinary
H3 build (``entries.build_entry`` for entry ``h3``) compiles it into its
workflow bundle; that build digest is checked separately from the media
digest. The generic per-call host then journals, submits, polls and
imports exactly as for any machine, over the pinned Modal SDK against
an intercepted control plane (no credential, network, deployment or
spend is real). The stand-in hands each spawned payload to the shipped
worker (``modal_worker.stage_job`` / ``result_document``), writes the
generated clip into the producer spool, deletes the staging, and only
then lets the host fetch — so the host imports solely the
manifest-listed bytes the worker returned, verified against the
manifest, once.

The generated media is a real three-second blue 608x352 clip at 24 fps
with a 440 Hz tone at 48000 Hz (H.264 video, AAC audio). Its encoder
(codecs as probed) and its actual SHA-256 are recorded and checked
against the manifest entry, the final spool bytes and the import.
RunPod's own machine path is proven by the companion file in the same
focused run, ``test_remote_machine_cpu.py``.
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
#: The approved offline H3 request fixture, embedded exactly: 128 UTF-8
#: bytes, no trailing newline. This is the source-free generation request
#: (empty media); the continuation fixture is deliberately not used.
H3_REQUEST_BYTES = b'{"version":2,"prompt":"A steady blue field with a soft tone.","duration":3,"media":[],"settings":{},"output":{"size":[608,352]}}'
H3_REQUEST_SHA256 = "c975062e4a4af5c1d4c19ad7c5850a471e2f5d0ff9cd742924f8c5738c01faa9"
#: The ordinary H3 build of that request, pinned for Plan 34. Checked
#: separately from the request digest and from the generated-media digest.
H3_BUILD_COMPILATION_SHA256 = "1449824d16581fe92012d43a010163fb4017b2fdd4af9472f944a31ca684d8ac"
H3_BUILD_JOB_SHA256 = "sha256:50fa9dd98a1bed8fd2debb110994befeadef74b4f51181e06ab15bcefc360075"
H3_BUILD_REQUEST_DIGEST = "7cdebbfb0e2479c06681f677cc643f5e494dcfcb36ef718174e57b45d42a446a"
CLOSURE = REPO / "tests/fixtures/h3_cpu/object_info_h3_runpod_graph_closure.json"
CLOSURE_SHA256 = "dcb0bc876df8d9e9ee173497bc1cbb3a148353de52cab54070da576ec6537623"
CLOSURE_PROVENANCE = REPO / "tests/fixtures/h3_cpu/object_info_h3_runpod_graph_closure.provenance.json"
#: The filtered object-info digest the closure's provenance pins (for Plan 34).
CLOSURE_FILTERED_SHA256 = "af9271339890a3dcc36f1068a51eadb4f5a3ccb67652e7ec63c3ec41926b0e55"
OUTPUT_NAME = "artifacts/h3-output.mp4"
#: The generated clip the stand-in worker publishes: H.264/AAC, as probed.
GENERATED_ENCODER = {"video": "h264", "audio": "aac"}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _probe(path: Path) -> dict:
    """The media facts of one file, probed from its real bytes with ffprobe."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
        check=True, capture_output=True, text=True, timeout=60).stdout
    doc = json.loads(out)
    video = next(s for s in doc["streams"] if s["codec_type"] == "video")
    audio = next(s for s in doc["streams"] if s["codec_type"] == "audio")
    rate = video["avg_frame_rate"]
    fps = int(rate.split("/")[0]) // int(rate.split("/")[1]) if "/" in rate else int(float(rate))
    return {
        "video": video["codec_name"], "audio": audio["codec_name"],
        "width": int(video["width"]), "height": int(video["height"]), "fps": fps,
        "sample_rate": int(audio["sample_rate"]), "duration": round(float(doc["format"]["duration"])),
        "encoder": (doc["format"].get("tags") or {}).get("encoder"),
    }


def _generate_clip(path: Path) -> dict:
    """Generate the three-second blue clip; record its encoder and actual digest."""
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "color=c=blue:s=608x352:r=24:d=3",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:d=3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ], check=True, timeout=120)
    data = path.read_bytes()
    probed = _probe(path)
    assert probed["video"] == GENERATED_ENCODER["video"] and probed["audio"] == GENERATED_ENCODER["audio"], probed
    assert (probed["width"], probed["height"], probed["fps"]) == (608, 352, 24), probed
    assert probed["sample_rate"] == 48000 and probed["duration"] == 3, probed
    return {"bytes": data, "sha256": _sha256(data), **probed}


def _ordinary_h3_build(job_dir: Path) -> dict:
    """Compile the embedded request through the ordinary H3 entry build.

    Returns the build-state digests. The compilation and job digests are
    pinned above; the request digest the build seals is pinned too, and
    the H3 node classes the built graph needs are in the closure fixture.
    """
    from astrid.core.generation import entries

    job_dir.mkdir(parents=True, exist_ok=True)
    request = job_dir / "request.json"
    request.write_bytes(H3_REQUEST_BYTES)
    built = entries.build_entry(
        entries.find_entry("h3"), {"request": str(request), "asset_map": {}}, job_dir / "built")
    assert built["assets"] == {}  # source-free: the fixture carries no media
    assert built["bindings"]["prompt"] == "A steady blue field with a soft tone."
    assert built["plan"]["compilation_digest"] == H3_BUILD_COMPILATION_SHA256
    assert built["plan"]["job_digest"] == H3_BUILD_JOB_SHA256
    classes = {node.class_type for node in built["workflow"].runtime_nodes().values()}
    assert {"MiniMaxH3AudioVAECompatibility", "MiniMaxH3ReferenceToVideo",
            "MiniMaxH3SigmaShift"} <= classes
    closure_classes = set(json.loads(CLOSURE.read_text(encoding="utf-8")))
    assert {name for name in classes if name.startswith("MiniMaxH3")} <= closure_classes
    state = json.loads((job_dir / "built" / "h3" / "build-state.json").read_text(encoding="utf-8"))
    assert state["request_digest"] == H3_BUILD_REQUEST_DIGEST
    return {"compilation_sha256": built["plan"]["compilation_digest"],
            "job_sha256": built["plan"]["job_digest"],
            "request_digest": state["request_digest"], "classes": sorted(classes)}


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
    any byte differing from an admitted digest — writes the generated
    clip plus undeclared files into the producer spool, bundles the
    result with ``result_document`` (manifest-listed outputs only) and
    deletes the staging tree, all before the host ever fetches.
    """

    def __init__(self, worker_root: Path, generated: dict):
        super().__init__()
        self.worker_root = Path(worker_root)
        self.generated = generated
        self.payloads: list[bytes] = []
        self.worker_digests: list[str] = []
        self.results: dict[str, object] = {}  # function id -> result bytes or the worker's exception
        self.staged_jobs: list[dict] = []
        self.check_reports: list[dict] = []
        self.manifest: dict | None = None
        self.tamper_input = False
        self.tamper_output = False

    def _deployment_object_info(self, payload: bytes) -> dict:
        """The stand-in deployment's ``/object_info``: the pinned H3 closure plus every class the job names.

        A real image reports ComfyUI's whole vocabulary, core loader/sampler nodes included, so the
        sealed projection it writes at build covers any admitted graph. Offline there is no ComfyUI
        to read, and the pinned fixtures hold only the H3 pack's own nodes; a stand-in that served
        just those would refuse the core nodes every H3 graph uses. It therefore declares exactly
        the classes its own job needs — spec-less, so no model-input requirement is invented for a
        node the fixtures do not cover — and the preflight stays non-vacuous on the graph it runs.
        """
        sealed = json.loads(CLOSURE.read_text(encoding="utf-8"))
        for graph in modal_worker.envelope_graphs(payload).values():
            for node in modal_worker.graph_nodes(graph):
                kind = node.get("class_type")
                if isinstance(kind, str) and kind:
                    sealed.setdefault(kind, {})
        return sealed

    def _FunctionPutInputs(self, request):
        payload = _spawned_payload(request)
        function_id = self.maps[-1]
        self.payloads.append(payload)
        self.worker_digests.append(json.loads(payload)["worker_sha256"])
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
                payload, object_info=self._deployment_object_info(payload), models_root=empty)
            self.check_reports.append(report)
            return json.dumps(report).encode("utf-8")
        if self.tamper_input:
            envelope = json.loads(payload)
            remote = next(name for name in envelope["files"] if name.endswith("source.json"))
            envelope["files"][remote] = base64.b64encode(b"tampered request").decode("ascii")
            payload = json.dumps(envelope, sort_keys=True).encode("utf-8")
        staged = modal_worker.stage_job(payload, self.worker_root)
        self.staged_jobs.append(staged["job"])
        out = staged["out"]
        (out / "artifacts").mkdir(parents=True)
        (out / OUTPUT_NAME).write_bytes(self.generated["bytes"])
        (out / "logs").mkdir()
        (out / "logs" / "engine.log").write_text("not a declared output")
        (out / "artifacts" / "undeclared.bin").write_bytes(b"never fetched")
        from astrid.core._shared.result_manifest import build_manifest, write_manifest

        # The manifest carries the admitted attempt's identities, exactly as the real worker
        # writes them: ``local_job`` reads the job document's ``task_identity``/``attempt_identity``
        # and the vibecomfy backend stamps them into the run manifest. Hard-coding them would pass
        # this file's direct test (whose own admitted attempt is intentionally ``t``/``a``) while
        # diverging from a real host's admission, which admits the attempt under Runtime's ids.
        job = staged["job"]
        # A host that admitted a build commitment (every H3 job does) injects its per-role
        # context into the job's execution inputs. The real worker recomputes the commitment and
        # the run manifest carries it as the output's ``provenance.build_commitment``; the host
        # refuses to publish an output whose commitment disagrees with the admitted task, attempt
        # or role. The stand-in echoes the admitted identity it was handed.
        build_context = (job.get("execution") or {}).get("build_execution_context")
        output_row: dict = {"path": OUTPUT_NAME, "name": "vibecomfy_run", "ordinal": 0,
                            "role": "result", "is_primary": True, "media_type": "video/mp4"}
        if isinstance(build_context, dict):
            output_row["provenance"] = {"build_commitment": {
                "version": build_context["version"],
                "namespace": build_context["namespace"],
                "computed_digest": build_context["expected_digest"],
                "task_id": build_context["task_id"],
                "attempt_id": build_context["attempt_id"],
                "output_role": build_context["output_role"],
            }}
        self.manifest = write_manifest(out / "manifest.json", build_manifest(
            kind="vibecomfy.run", inputs={}, outputs=[output_row],
            created="2026-12-13T00:00:00Z", schema_version=2, warnings=[],
            task_id=job["task_identity"], attempt_id=job["attempt_identity"]))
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
        generated=_generate_clip(tmp_path / "generated-input.mp4"),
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
    request = tmp_path / "request.json"
    request.write_bytes(H3_REQUEST_BYTES)
    assert len(H3_REQUEST_BYTES) == 128 and _sha256(request.read_bytes()) == H3_REQUEST_SHA256
    job = MachineJob(
        entry="h3", mode=None, policy=policy,
        inputs={"source": str(request), "workflow_inputs": "{}"},
        invocation_id="i", task_id="t", attempt_id="a", scratch=tmp_path / "scratch",
        progress_path=tmp_path / "progress.json", attempt=attempt,
        requirements={"engine": "comfyui"},
        input_identity={"source": H3_REQUEST_SHA256})
    # Runtime admits the attempt against the digest of the worker's request document.
    digest = MachineJob.worker_digest({
        "entry": job.entry, "mode": job.mode, "align": job.align, "policy": job.policy,
        "requirements": job.requirements, "files": job.input_identity, "code_approvals": job.code_approvals,
        "execution": {k: v for k, v in job.inputs.items() if k not in job.files}})
    attempt = replace(attempt, approval_sha256=digest)
    job = replace(job, attempt=attempt)
    job.scratch.mkdir(parents=True, exist_ok=True)
    host = selected.for_host(owner, attempt=attempt)
    journal = _PaidCallJournal(attempt, approval_ref=reference, excluded_roots=(job.scratch,))
    return SimpleNamespace(attempt=attempt, job=job, policy=policy, host=host, owner=owner,
                           journal=journal, approver=approver, selected=selected, pin=pin,
                           output=job.scratch / "outputs", generated=stub.generated)


def _receipt(s) -> object:
    with s.journal._transaction(s.attempt) as db:
        return s.journal._row(db, s.attempt)["receipt"]


def _destination_files(destination: Path) -> set[str]:
    if not destination.exists():
        return set()
    return {path.relative_to(destination).as_posix() for path in destination.rglob("*") if path.is_file()}


def test_the_offline_fixture_h3_build_and_closure_are_pinned_for_plan_34(tmp_path):
    """Embedded request bytes, ordinary H3 build digest, and the closure preflight reads."""
    assert len(H3_REQUEST_BYTES) == 128 and not H3_REQUEST_BYTES.endswith(b"\n")
    assert _sha256(H3_REQUEST_BYTES) == H3_REQUEST_SHA256
    assert json.loads(H3_REQUEST_BYTES) == {
        "version": 2, "prompt": "A steady blue field with a soft tone.", "duration": 3,
        "media": [], "settings": {}, "output": {"size": [608, 352]}}
    build = _ordinary_h3_build(tmp_path / "h3-build")
    assert build["compilation_sha256"] == H3_BUILD_COMPILATION_SHA256
    assert build["job_sha256"] == H3_BUILD_JOB_SHA256
    assert build["request_digest"] == H3_BUILD_REQUEST_DIGEST
    assert _sha256(CLOSURE.read_bytes()) == CLOSURE_SHA256
    provenance = json.loads(CLOSURE_PROVENANCE.read_text(encoding="utf-8"))
    assert provenance["filtered_object_info_sha256"] == CLOSURE_FILTERED_SHA256
    assert provenance["required_class_count"] == len(
        json.loads(CLOSURE.read_text(encoding="utf-8"))) == 18


def test_ordinary_h3_path_imports_valid_media_once_from_the_result_document(h3_setup, stub, tmp_path):
    s = h3_setup
    result = run(s)

    assert (result["process_id"], result["returncode"]) == (4242, 0)
    assert s.journal.call_id(s.attempt) == "fc-1"
    # One intercepted spawn per function: the CPU preflight, then the GPU job.
    assert stub.maps == ["fu-check", "fu-job"]
    assert [json.loads(payload)["job"]["entry"] for payload in stub.payloads] == ["h3", "h3"]
    assert stub.check_reports == [
        {"schema": modal_worker.CHECK_SCHEMA, "checked": True, "problems": [], "refusals": []}]
    # The payload build digest, checked separately from the media digest:
    # every spawn carried the admitted worker digest of its job document.
    assert stub.worker_digests == [MachineJob.worker_digest(json.loads(p)["job"]) for p in stub.payloads]

    # The shipped worker staged the H3 job by admitted digest and refused nothing.
    staged = stub.staged_jobs[0]
    assert staged["entry"] == "h3"
    digests = staged["admission"]["file_sha256"]
    assert digests[modal_worker.JOB_ROOT + "/in/source.json"] == H3_REQUEST_SHA256
    # Producer staging was deleted before the host fetched.
    assert not stub.worker_root.exists()

    # The normal verified import: only manifest-listed bytes, digests checked.
    files = _verified_files(s.output, result["manifest_sha256"], s.attempt)
    assert result["files"] == {name: str(s.output / name) for name in files}
    assert _destination_files(s.output) == {"manifest.json", OUTPUT_NAME}
    imported = (s.output / OUTPUT_NAME).read_bytes()
    assert imported == s.generated["bytes"]
    # Final spool and import both name the generated bytes, by digest and probe.
    assert _sha256(imported) == s.generated["sha256"]
    probed = _probe(s.output / OUTPUT_NAME)
    assert probed["video"] == s.generated["video"] == GENERATED_ENCODER["video"]
    assert probed["audio"] == s.generated["audio"] == GENERATED_ENCODER["audio"]
    assert (probed["width"], probed["height"], probed["fps"], probed["sample_rate"]) == (608, 352, 24, 48000)
    manifest = json.loads((s.output / "manifest.json").read_text(encoding="utf-8"))
    assert manifest == stub.manifest
    assert manifest["outputs"][0]["content_hash"] == "sha256:" + s.generated["sha256"]
    assert manifest["outputs"][0]["bytes"] == len(imported)
    # The provider/result digest the publication is recorded under (Plan 34).
    assert result["manifest_sha256"] == _sha256((s.output / "manifest.json").read_bytes())
    assert _receipt(s)
    # The H3 build digest, checked separately from the media and result digests.
    build = _ordinary_h3_build(tmp_path / "h3-build-check")
    assert build["job_sha256"] == H3_BUILD_JOB_SHA256 and build["compilation_sha256"] == H3_BUILD_COMPILATION_SHA256
    assert len({build["job_sha256"], result["manifest_sha256"], s.generated["sha256"]}) == 3


def test_h3_input_digest_mismatch_refuses_in_the_worker_and_never_falls_back(h3_setup, stub):
    s = h3_setup
    stub.tamper_input = True
    with pytest.raises(MachineRunError, match="admitted digest"):
        run(s)
    # The preflight passed, the worker refused the tampered request, and no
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
    assert (s.output / OUTPUT_NAME).read_bytes() == s.generated["bytes"]
    assert _sha256((s.output / OUTPUT_NAME).read_bytes()) == s.generated["sha256"]
    assert not stub.worker_root.exists()

    # The publication is durable: another restart imports nothing again.
    assert restart()["files"] == result["files"]
    assert stub.maps == ["fu-check", "fu-job"] and publications == [s.output]

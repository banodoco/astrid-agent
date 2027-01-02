"""The deployable Modal worker (Plan 133 M7): payload shipping, the CPU preflight, the result
document, the pinned decoration and the host approval issuer. Offline: the SDK's gRPC stub is
replaced, no network is reachable, and the image is never built."""

import base64
import hashlib
import importlib.util
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import modal
import modal.client
import pytest
from modal.file_pattern_matcher import NON_PYTHON_FILES, FilePatternMatcher
from modal_proto import api_pb2 as pb
from packaging.requirements import Requirement

from astrid.core._shared.result_manifest import build_manifest, write_manifest
from astrid.core.execution.machine_attempts import _verified_files
from astrid.core.execution.machine_run import MachineJob, MachineRunError
from astrid.core.generation.placement import price_card_ceiling
from astrid.packs.cloud_tools import bake, modal_worker, pinning, reference_pricing
from astrid.core.generation import baked_object_info
from astrid.core.generation.baked_object_info import (
    BakedManifestError,
    MANIFEST_NAME,
    OBJECT_INFO_NAME,
    canonical_bytes,
    normalize_object_info,
    object_info_sha256,
    read_baked_manifest,
    write_baked_manifest,
)
from astrid.core.generation.vibecomfy_dependency import VIBECOMFY_ENGINE_REVISION
from astrid.packs.cloud_tools.transfer import DEFAULT_LIMITS, LimitError
from astrid.packs.cloud_tools.transport import CallResult
from astrid.packs.cloud_tools.worker import load_worker_manifest, verify_worker_bundle
from tests.packs.cloud_tools.test_submit import (  # noqa: E402
    PAID_BOUNDARY,
    PRICE_KEYS,
    PRICED,
    Stub,
    load_machine,
    pin,  # noqa: F401, F811 - fixture
    run,
    setup,  # noqa: F401, F811 - fixture
)

PACK = Path(modal_worker.__file__).parent
REPO_ROOT = PACK.resolve().parents[2]
CLIP = b"clip-bytes"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class GpuStub(Stub):
    """The shared stand-in, for the deployment the pin names: one pinned GPU and a CPU check function."""

    def __init__(self, gpu="L40S"):
        super().__init__()
        self.gpu = gpu
        self.maps = []  # the function of every spawn, in order

    def _with_gpu(self, response):
        for ranked in response.function.ranked_functions:
            config = ranked.function.resources.gpu_config
            if self.gpu:
                config.gpu_type, config.count = self.gpu, 1
        return response

    def _FunctionGet(self, request):
        response = self._with_gpu(super()._FunctionGet(request))
        response.function_id = "fu-check" if request.object_tag == "check_job" else "fu-job"
        return response

    def _FunctionGetById(self, request):
        return self._with_gpu(super()._FunctionGetById(request))

    def _FunctionMap(self, request):
        self.maps.append(request.function_id)
        return super()._FunctionMap(request)


@pytest.fixture
def stub(monkeypatch):
    stand_in = GpuStub()
    client = modal.client._Client("https://fake.invalid", pb.CLIENT_TYPE_CLIENT, ("id", "secret"))
    client._control_plane_stub = stand_in
    monkeypatch.setattr(
        modal.client.Client, "from_credentials", classmethod(lambda cls, token_id, token_secret: client))
    return stand_in


def graph_job(job, path: Path, graph: dict) -> MachineJob:
    """The attempt's job, shipping one ComfyUI graph as its ``source`` file input."""
    from dataclasses import replace

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(graph), encoding="utf-8")
    return replace(job, inputs={"source": str(path), "workflow_inputs": "{}"}, input_identity={"source": sha256(path.read_bytes())})


def graph_report(problems=()):
    return {"schema": modal_worker.CHECK_SCHEMA, "checked": True, "problems": list(problems)}


def vibecomfy_run(out: Path) -> dict:
    """An ordinary ``vibecomfy.run`` result directory: the manifest and one primary output."""
    (out / "artifacts").mkdir(parents=True)
    (out / "artifacts" / "clip.mp4").write_bytes(CLIP)
    (out / "logs").mkdir()
    (out / "logs" / "engine.log").write_text("not a declared output")
    return write_manifest(out / "manifest.json", build_manifest(
        kind="vibecomfy.run", inputs={},
        outputs=[{"path": "artifacts/clip.mp4", "name": "vibecomfy_run", "ordinal": 0, "role": "result",
                   "is_primary": True, "media_type": "video/mp4"}],
        created="2026-12-13T00:00:00Z", schema_version=2, warnings=[], task_id="t", attempt_id="a"))


# -- inputs travel by digest ------------------------------------------------------------------------


def test_inputs_travel_by_digest_and_a_changed_one_is_refused(setup, tmp_path):  # noqa: F811 - fixture imported above
    s = setup
    source = tmp_path / "source.bin"
    source.write_bytes(b"video bytes")
    from dataclasses import replace

    job = replace(s.job, inputs={"source": str(source), "workflow_inputs": "{}"},
                  input_identity={"source": sha256(b"video bytes")})
    payload = modal_worker.ship_job(job, tmp_path / "staging")
    envelope = json.loads(payload)
    remote = modal_worker.JOB_ROOT + "/in/source.bin"
    document = envelope["job"]

    assert envelope["schema"] == modal_worker.PAYLOAD_SCHEMA
    assert envelope["worker_sha256"] == MachineJob.worker_digest(document)
    assert base64.b64decode(envelope["files"][remote]) == b"video bytes"
    assert document["admission"]["file_sha256"][remote] == sha256(b"video bytes")
    assert document["admission"]["file_sha256"][modal_worker.JOB_ROOT + "/selection.tar.gz"]
    assert document["execution"]["source"] == remote
    assert document["generation_settings"] == {"models": {"trust_unchanged": True}}

    staged = modal_worker.stage_job(payload, tmp_path / "worker")
    assert staged["job"] == document and staged["worker_sha256"] == envelope["worker_sha256"]
    assert (tmp_path / "worker" / "in" / "source.bin").read_bytes() == b"video bytes"
    assert json.loads(staged["job_file"].read_bytes()) == document
    assert staged["job_file"].read_bytes() == json.dumps(document, sort_keys=True, indent=2).encode() + b"\n"

    # A byte changed in transit is refused against the admitted digest, before anything runs.
    tampered = json.loads(payload)
    tampered["files"][remote] = base64.b64encode(b"video byteS").decode()
    with pytest.raises(modal_worker.WorkerRefusal, match="admitted digest"):
        modal_worker.stage_job(json.dumps(tampered).encode(), tmp_path / "tampered")
    incomplete = json.loads(payload)
    incomplete["files"].pop(remote)
    with pytest.raises(modal_worker.WorkerRefusal, match="missing an admitted file"):
        modal_worker.stage_job(json.dumps(incomplete).encode(), tmp_path / "incomplete")
    # A path outside the job root is refused as well.
    escaping = json.loads(payload)
    escaping["files"]["/etc/passwd"] = base64.b64encode(b"root").decode()
    with pytest.raises(ValueError):
        modal_worker.stage_job(json.dumps(escaping).encode(), tmp_path / "escaping")
    assert not (tmp_path / "escaping" / "etc").exists()
    # A local file that differs from its admitted digest never ships.
    source.write_bytes(b"other bytes")
    with pytest.raises(modal_worker.WorkerRefusal, match="admitted digest"):
        modal_worker.ship_job(job, tmp_path / "staging-2")


def test_the_payload_keeps_the_transfer_limits(monkeypatch):
    local = Path(__file__)
    files = {f"{modal_worker.JOB_ROOT}/in/{name}": local for name in ("a", "b")}
    admitted = {"admission": {"file_sha256": {name: "0" * 64 for name in files}}}
    monkeypatch.setattr(modal_worker, "DEFAULT_LIMITS", DEFAULT_LIMITS.__class__(max_files=1))
    with pytest.raises(LimitError, match="transfer limits"):
        modal_worker.pack_payload(admitted, files)
    monkeypatch.setattr(modal_worker, "DEFAULT_LIMITS", DEFAULT_LIMITS.__class__(max_total_bytes=1))
    with pytest.raises(LimitError, match="transfer limits"):
        modal_worker.pack_payload(admitted, {next(iter(files)): local})


# -- the result document round-trips through _publish and the host import ---------------------------


def test_result_document_round_trips_through_publish_and_the_host_import(setup, stub, tmp_path):  # noqa: F811 - fixture imported above
    s = setup
    out = tmp_path / "out"
    manifest = vibecomfy_run(out)
    document = modal_worker.result_document(out, process_id=4242, returncode=0)
    assert document["schema"] == s.pin.RESULT_SCHEMA == modal_worker.RESULT_SCHEMA
    assert (document["process_id"], document["returncode"]) == (4242, 0)
    assert [item["path"] for item in document["outputs"]] == ["artifacts/clip.mp4"]  # the log is not declared
    assert base64.b64decode(document["outputs"][0]["content_b64"]) == CLIP

    stub.state = "succeeded"
    stub.result = json.dumps(document).encode("utf-8")
    destination = s.job.scratch / "outputs"
    result = run(s)
    files = _verified_files(destination, result["manifest_sha256"], s.attempt)  # the host's import check
    assert result["files"] == {name: str(destination / name) for name in files}
    assert (destination / "artifacts" / "clip.mp4").read_bytes() == CLIP
    written = json.loads((destination / "manifest.json").read_bytes())
    assert written == manifest and written["outputs"][0]["content_hash"] == "sha256:" + sha256(CLIP)
    assert stub.maps == ["fu-job"]


# -- the CPU check refuses a graph before any GPU call ---------------------------------------------------


OBJECT_INFO = {
    "CheckpointLoaderSimple": {"input": {"required": {
        "ckpt_name": [["model-a.safetensors", "model-b.safetensors"]]}}},
    "KSampler": {"input": {"required": {"steps": ("INT",)}}},
}


@pytest.mark.parametrize("graph, expected", [
    ({"1": {"class_type": "NopeLoader"}}, "unknown class_type 'NopeLoader'"),
    ({"1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "missing.safetensors"}}},
     "names missing ckpt_name 'missing.safetensors'"),
    ({"nodes": [{"id": 1, "class_type": "NopeLoader"}]}, "unknown class_type"),
    ({"custody": {"scopes": [{"nodes": [{"class_type": "NopeLoader"}]}]}}, "unknown class_type"),
])
def test_graph_problems_name_the_missing_node_or_model_file(tmp_path, graph, expected):
    models = tmp_path / "models"
    (models / "checkpoints").mkdir(parents=True)
    (models / "checkpoints" / "model-a.safetensors").write_bytes(b"a")
    assert modal_worker.list_models(models) == {"checkpoints/model-a.safetensors"}
    problems = modal_worker.graph_problems(graph, OBJECT_INFO, {"checkpoints/model-a.safetensors"})
    assert len(problems) == 1 and expected in problems[0]
    good = {"1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "model-a.safetensors"}},
            "2": {"class_type": "KSampler", "inputs": {"steps": 4}}}
    assert modal_worker.graph_problems(good, OBJECT_INFO, set()) == []  # listed by ComfyUI, so not a file lookup
    volume = {"1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "checkpoints/model-a.safetensors"}}}
    assert modal_worker.graph_problems(volume, OBJECT_INFO, {"checkpoints/model-a.safetensors"}) == []


def test_a_graph_naming_a_missing_node_is_refused_by_the_cpu_check_with_no_gpu_call(setup, stub):  # noqa: F811 - fixture imported above
    s = setup
    s.job = graph_job(s.job, s.job.scratch / "graph.json", {"1": {"class_type": "NopeLoader"}})
    stub.state = "succeeded"
    stub.result = json.dumps(graph_report(["source: node 0 names unknown class_type 'NopeLoader'"])).encode("utf-8")
    with pytest.raises(s.pin.GraphRefused, match="NopeLoader"):
        s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    assert "fu-check" in stub.maps and "fu-job" not in stub.maps  # the CPU function ran; no GPU spawn

    stub.result = json.dumps(graph_report()).encode("utf-8")
    assert s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY) == "fc-1"
    assert stub.maps[-1] == "fu-job" and set(stub.maps) == {"fu-check", "fu-job"}


def test_check_report_reads_the_shipped_graph_without_starting_comfyui(setup, tmp_path):  # noqa: F811 - fixture imported above
    s = setup
    plain = s.job
    s.job = graph_job(s.job, s.job.scratch / "graph.json",
                      {"1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "missing.safetensors"}}})
    payload = modal_worker.ship_job(s.job, tmp_path / "staging")
    assert set(modal_worker.envelope_graphs(payload)) == {"source"}
    report = modal_worker.check_report(payload, object_info=OBJECT_INFO, models_root=tmp_path / "models")
    assert report["checked"] is True and "missing.safetensors" in report["problems"][0]
    assert modal_worker.envelope_graphs(modal_worker.ship_job(plain, tmp_path / "staging-plain")) == {}
    # No ``baked_dir`` was named, so there is no image manifest to seal and the report says so
    # rather than substituting the app, the function or the host's own files for the image's.
    assert modal_worker.check_report(modal_worker.ship_job(plain, tmp_path / "staging-plain"),
                                     object_info=OBJECT_INFO) == {
        "schema": modal_worker.CHECK_SCHEMA, "checked": False, "problems": [], "refusals": [],
        "object_info_sha256": object_info_sha256(OBJECT_INFO), "baked_manifest_sha256": None}


def test_a_graph_input_present_but_undecodable_is_refused_not_skipped(setup, tmp_path):  # noqa: F811
    s = setup
    s.job = graph_job(s.job, s.job.scratch / "graph.json", {"1": {"class_type": "KSampler"}})
    payload = json.loads(modal_worker.ship_job(s.job, tmp_path / "staging").decode("utf-8"))
    remote = payload["job"]["execution"]["source"]
    assert remote.endswith(".json") and remote in payload["files"]

    # Declared but its bytes no longer decode: a refusal, never read as "ships no graph".
    payload["files"][remote] = base64.b64encode(b"not a comfyui graph").decode("utf-8")
    corrupt = json.dumps(payload).encode("utf-8")
    with pytest.raises(modal_worker.GraphDecodeError, match="could not be decoded"):
        modal_worker.envelope_graphs(corrupt)
    report = modal_worker.check_report(corrupt, object_info=OBJECT_INFO)
    assert report["checked"] is True and report["refusals"] == []
    assert any(remote in problem for problem in report["problems"])

    # Declared but its bytes are not among the shipped files: also a refusal.
    missing = json.loads(json.dumps(payload))
    del missing["files"][remote]
    with pytest.raises(modal_worker.GraphDecodeError, match="not among the shipped files"):
        modal_worker.envelope_graphs(json.dumps(missing).encode("utf-8"))

    # The host refuses before it ever spawns the CPU check or a GPU call.
    machine_module = sys.modules[type(load_machine()._entry).__module__]
    with pytest.raises(MachineRunError, match="could not be read back"):
        machine_module.check_graph(transport=object(), deployment=object(), payload=corrupt)


def test_a_failed_cpu_check_is_reported_not_spawned(setup, stub):  # noqa: F811 - fixture imported above
    s = setup
    s.job = graph_job(s.job, s.job.scratch / "graph.json", {"1": {"class_type": "KSampler"}})
    stub.state = "failed"
    with pytest.raises(MachineRunError, match="CPU check"):
        s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    assert "fu-job" not in stub.maps


def _baked_dir(path: Path, object_info: dict) -> Path:
    """A ``/astrid-baked`` directory as the image build leaves it: projected, sealed and prepared.

    Two manifests live there and they seal different things: ``baked-manifest.json`` records the
    projection (its digest is the ``object_info_sha256`` a check report carries), and
    ``baked-engine.json`` records the prepared engine itself (its digest is the
    ``baked_manifest_sha256`` a deployment pin records).
    """
    path.mkdir(parents=True, exist_ok=True)
    sealed, provenance = normalize_object_info(object_info)
    (path / OBJECT_INFO_NAME).write_bytes(canonical_bytes(sealed) + b"\n")
    write_baked_manifest(path / MANIFEST_NAME, object_info_sha256=object_info_sha256(sealed),
                         provenance=provenance, required_nodes=sorted(sealed))
    (path / PurePosixPath(modal_worker.BAKED_MANIFEST_PATH).name).write_bytes(
        canonical_bytes({"schema": "astrid.baked-engine/v1", "comfy_root": "/comfy"}) + b"\n")
    return path


def _engine_seal(baked: Path) -> str:
    """The digest of the image's own prepared-engine manifest, as the pin records it."""
    return "sha256:" + hashlib.sha256(
        (baked / PurePosixPath(modal_worker.BAKED_MANIFEST_PATH).name).read_bytes()).hexdigest()


def _check_payload(setup, tmp_path, graph):
    setup.job = graph_job(setup.job, setup.job.scratch / "graph.json", graph)
    return modal_worker.ship_job(setup.job, tmp_path / "staging")


def test_check_report_reads_the_sealed_projection_and_never_boots_comfyui(setup, tmp_path, monkeypatch):  # noqa: F811
    payload = _check_payload(setup, tmp_path,
                             {"1": {"class_type": "CheckpointLoaderSimple",
                                    "inputs": {"ckpt_name": "checkpoints/model-a.safetensors"}}})

    def refuse_to_boot(*_args, **_kwargs):
        raise AssertionError("the preflight must not boot ComfyUI")

    monkeypatch.setattr(modal_worker, "comfy_object_info", refuse_to_boot)
    baked = _baked_dir(tmp_path / "baked", OBJECT_INFO)
    seal = read_baked_manifest(baked / MANIFEST_NAME)["object_info_sha256"]
    report = modal_worker.check_report(payload, baked_dir=baked,
                                       inventory={"checkpoints/model-a.safetensors"})
    # The report carries the deployment's own seals, read from the image manifest it was built with.
    assert report == {"schema": modal_worker.CHECK_SCHEMA, "checked": True, "problems": [], "refusals": [],
                      "object_info_sha256": seal, "baked_manifest_sha256": _engine_seal(baked)}
    assert modal_worker.report_seals(report) == {"object_info_sha256": seal,
                                                 "baked_manifest_sha256": _engine_seal(baked)}
    assert modal_worker.report_seal(report) == seal
    missing = modal_worker.check_report(payload, baked_dir=baked, inventory=set())
    assert any("checkpoints/model-a.safetensors" in problem for problem in missing["problems"])


def test_every_check_report_carries_the_deployment_seal_from_its_own_image_manifest(setup, tmp_path):  # noqa: F811
    """The seal a report carries is the deployment's: read from its image manifest, reported even with no graph."""
    plain = modal_worker.ship_job(setup.job, tmp_path / "staging-plain")
    assert modal_worker.envelope_graphs(plain) == {}
    baked = _baked_dir(tmp_path / "baked", OBJECT_INFO)
    seal = read_baked_manifest(baked / MANIFEST_NAME)["object_info_sha256"]
    # A job that ships no graph reports the deployment's seal just the same: the host binds an H3
    # build commitment to it even when there is no graph to check.
    manifest_seal = _engine_seal(baked)
    assert modal_worker.baked_manifest_seal(baked_dir=baked) == manifest_seal
    assert manifest_seal != seal  # one seals the prepared engine, the other the projection
    assert modal_worker.check_report(plain, baked_dir=baked) == {
        "schema": modal_worker.CHECK_SCHEMA, "checked": False, "problems": [], "refusals": [],
        "object_info_sha256": seal, "baked_manifest_sha256": manifest_seal}
    # Both seals an operator records in a pin are read back from the report, never derived here.
    assert modal_worker.report_seals(modal_worker.check_report(plain, baked_dir=baked)) == {
        "object_info_sha256": seal, "baked_manifest_sha256": manifest_seal}
    assert modal_worker.sealed_projection(baked_dir=baked) == seal == object_info_sha256(OBJECT_INFO)
    # The offline proof's injected projection stands in for the image's; its digest is the seal, and
    # an image that is not on this disk reports no manifest digest rather than a manufactured one.
    assert modal_worker.check_report(plain, object_info=OBJECT_INFO) == {
        "schema": modal_worker.CHECK_SCHEMA, "checked": False, "problems": [], "refusals": [],
        "object_info_sha256": object_info_sha256(OBJECT_INFO), "baked_manifest_sha256": None}
    assert modal_worker.baked_manifest_seal(baked_dir=tmp_path / "absent") is None
    # Only a seal of the agreed shape is read back; a missing or malformed one is "none".
    assert modal_worker.report_seal({"object_info_sha256": seal}) == seal
    assert modal_worker.report_seal(graph_report()) is None
    assert modal_worker.report_seal({"object_info_sha256": None}) is None
    assert modal_worker.report_seal({"object_info_sha256": "sha256:nothex"}) is None
    assert modal_worker.report_seal({"object_info_sha256": "sha256:" + "AB" * 32}) is None
    assert modal_worker.report_seal(b"not json") is None
    # Only a job carrying an admitted H3 build commitment is preflighted for its seal alone.
    assert modal_worker.ships_build_commitment(plain) is False
    assert modal_worker.ships_build_commitment(b"not json") is False
    committed = json.loads(plain.decode("utf-8"))
    committed["job"]["execution"]["build_execution_context"] = {"expected_digest": "sha256:" + "11" * 32}
    assert modal_worker.ships_build_commitment(json.dumps(committed).encode("utf-8")) is True


def test_check_report_refuses_a_missing_or_tampered_projection(setup, tmp_path):  # noqa: F811
    payload = _check_payload(setup, tmp_path, {"1": {"class_type": "KSampler"}})
    with pytest.raises(BakedManifestError):
        modal_worker.check_report(payload, baked_dir=tmp_path / "absent")
    baked = _baked_dir(tmp_path / "baked", OBJECT_INFO)
    (baked / OBJECT_INFO_NAME).write_bytes(b'{"tampered": true}')
    with pytest.raises(BakedManifestError):
        modal_worker.check_report(payload, baked_dir=baked)


def test_an_h3_job_whose_deployment_reports_no_seal_is_refused_before_any_gpu_call(
        setup, stub):  # noqa: F811 - fixture imported above
    """The seal of an H3 build commitment is REQUIRED: a deployment reporting none never reaches the GPU."""
    from dataclasses import replace

    s = setup
    stub.state = "succeeded"  # every preflight answers; only what it reports varies below
    context = {"version": 1, "namespace": "h3_av.build.v1", "expected_digest": "sha256:" + "11" * 32,
               "task_id": "t", "attempt_id": "a", "output_role": "vibecomfy_run:0"}
    s.job = replace(s.job, inputs={"build_execution_context": context})
    stub.result = json.dumps(graph_report()).encode("utf-8")  # the deployment reports no seal at all
    with pytest.raises(s.pin.SealUnavailableError, match="reported no sealed projection digest"):
        s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    assert stub.maps == ["fu-check"]  # the CPU check ran; no GPU was spawned
    for malformed in ({"object_info_sha256": None}, {"object_info_sha256": "sha256:nothex"},
                      {"object_info_sha256": "sha256:" + "AB" * 32}):
        stub.result = json.dumps({**graph_report(), **malformed}).encode("utf-8")
        with pytest.raises(s.pin.SealUnavailableError, match="reported no sealed projection digest"):
            s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    assert stub.maps == ["fu-check"] * 4  # four preflights so far; none reached the GPU

    # A deployment that reports its seal is handed off across the host's paid boundary: what an
    # H3 build commitment binds there is the deployment's seal, not this host's /astrid-baked.
    seal = "sha256:" + "ab" * 32
    stub.result = json.dumps({**graph_report(), "object_info_sha256": seal}).encode("utf-8")
    seen = []
    assert s.host.submit(s.job, cancelled=lambda: False,
                         before_paid_call=lambda: seen.append(baked_object_info.deployment_seal())) == "fc-1"
    assert seen == [seal] and stub.maps == ["fu-check"] * 5 + ["fu-job"]
    assert baked_object_info.deployment_seal() is None  # the handoff never outlives the attempt
    # A graph-less job with no build commitment is not preflighted at all, as before.
    plain = replace(s.job, inputs={})
    assert s.host.submit(plain, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY) == "fc-1"
    assert stub.maps == ["fu-check"] * 5 + ["fu-job"] * 2


def test_check_report_defines_parity_as_live_equals_sealed_plus_inventory(setup, tmp_path):  # noqa: F811
    payload = _check_payload(setup, tmp_path, {"1": {"class_type": "KSampler"}})
    sealed, _ = normalize_object_info(OBJECT_INFO)
    live = {"CheckpointLoaderSimple": {"input": {"required": {
                "ckpt_name": [["checkpoints/model-a.safetensors"]]}}},
            "KSampler": {"input": {"required": {"steps": ("INT",)}}}}
    held = {"checkpoints/model-a.safetensors"}
    assert modal_worker.check_report(payload, object_info=sealed, inventory=held, live=live)["problems"] == []
    broken = modal_worker.check_report(payload, object_info=sealed,
                                       inventory={"checkpoints/other.safetensors"}, live=live)
    assert any("sealed projection plus the volume inventory" in problem for problem in broken["problems"])


def test_a_node_absent_from_the_sealed_projection_is_a_structured_cpu_import_refusal(setup, tmp_path):  # noqa: F811
    payload = _check_payload(setup, tmp_path, {"1": {"class_type": "NopeLoader"}})
    report = modal_worker.check_report(payload, object_info=OBJECT_INFO)
    assert report["refusals"] == [{
        "reason": "cpu_import_failed", "node": "NopeLoader", "pack": modal_worker.APP_NAME,
        "error_class": "ImportError",
        "fixes": [{"kind": "human", "then_argv": ["astrid", "cloud_tools", "status", "--json"]}]}]


# -- the pin and the deployed GPU ------------------------------------------------------------------------


def test_the_pin_names_the_l40s_the_h3_weights_volume_and_a_600_second_call():
    module = sys.modules[type(load_machine()._entry).__module__]
    assert module.DEPLOYMENT["cache_volume"] == "astrid-r18-h3av-weights" == modal_worker.VOLUME
    assert module.DEPLOYMENT["gpu"] == "L40S" == modal_worker.GPU
    assert module.DEPLOYMENT["max_run_seconds"] == 600 == modal_worker.TIMEOUT_S
    assert module.DEPLOYMENT["image_id"] is None
    assert all(module.DEPLOYMENT[key] is None for key in PRICE_KEYS)
    assert module.gpu_refusal([("L40S", 1)], "L40S") is None
    assert "no GPU" in module.gpu_refusal([], "L40S")
    assert "1xH100" in module.gpu_refusal([("H100", 1)], "L40S")
    assert "2xL40S" in module.gpu_refusal([("L40S", 2)], "L40S")


def test_deployment_pricing_stays_unpriced_while_no_price_card_is_pinned():
    """The shipped unpinned state: an unknown price stays unknown (``None``), never zero."""
    module = sys.modules[type(load_machine()._entry).__module__]
    assert all(module.DEPLOYMENT[key] is None for key in PRICE_KEYS)
    assert module.deployment_pricing() == {
        "priced": False, "conservative_ceiling_usd_micros": None,
        "conservative_ceiling_usd": None, "max_run_seconds": 600}


def test_deployment_pricing_is_the_pack_s_own_reference_for_the_pinned_gpu():
    """The reference is pack source: the pin's card is the other operand, never the reference (F9).

    Editing the pinned card — an agent can, it is under the runtime data root — changes nothing here.
    """
    module = sys.modules[type(load_machine()._entry).__module__]
    pinned = {**module.DEPLOYMENT, "image_id": "im-pinned", **dict.fromkeys(PRICE_KEYS, 0)}
    ceiling = price_card_ceiling(reference_pricing.PRICE_CARDS["L40S"], reference_pricing.MAX_RUN_SECONDS)

    assert module.deployment_pricing(pinned) == {
        "priced": True, "conservative_ceiling_usd_micros": ceiling,
        "conservative_ceiling_usd": round(ceiling / 1_000_000, 6),
        "max_run_seconds": reference_pricing.MAX_RUN_SECONDS}
    # A GPU this pack deploys no worker for, or no recorded deployment at all, stays unknown, never zero.
    assert module.deployment_pricing({**pinned, "gpu": "T4"})["priced"] is False
    assert module.deployment_pricing(module.DEPLOYMENT)["priced"] is False


def test_a_deployment_without_the_pinned_gpu_is_refused_before_any_spawn(setup, stub):  # noqa: F811 - fixture imported above
    s = setup
    stub.gpu = "H100"
    with pytest.raises(s.pin.GpuMismatchError, match="1xH100"):
        s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    assert stub.maps == [] and stub.uploads == []
    stub.gpu = None
    with pytest.raises(s.pin.GpuMismatchError, match="no GPU"):
        s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    assert stub.maps == []


def test_price_and_approval_bound_the_call_before_the_worker(setup, stub, monkeypatch):  # noqa: F811 - fixture imported above
    s = setup
    priced = {**s.pin.DEPLOYMENT, **PRICED}
    monkeypatch.setattr(s.pin, "DEPLOYMENT", {**priced, "usd_micros_per_second": 2})
    with pytest.raises(s.pin.CostOverageError):
        s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    monkeypatch.setattr(s.pin, "DEPLOYMENT", priced)
    s.approver.now += 61
    with pytest.raises(s.pin.ApprovalStaleError):
        s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    assert stub.calls == [] and stub.maps == []


# -- the deployable app ----------------------------------------------------------------------------------


def load_deployable(monkeypatch):
    """Import the deployable module as ``modal deploy`` does, recording every function decoration."""
    recorded = {}
    monkeypatch.setattr(modal.App, "function", lambda self, **options: lambda function: recorded.setdefault(
        function.__name__, (options, function)) and None)
    spec = importlib.util.spec_from_file_location("astrid_modal_worker_under_test", modal_worker.__file__)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, recorded


def test_both_functions_carry_the_pinned_decoration(monkeypatch):
    module, recorded = load_deployable(monkeypatch)
    assert module.app.name == "astrid-cloud-tools" and module.app._local_state.tags == {"astrid": "cloud-tools"}
    job = recorded["run_job"][0]
    assert job["gpu"] == "L40S" and job["timeout"] == 600 and job["startup_timeout"] == 180
    assert job["retries"] == 0 and job["min_containers"] == 0 and job["max_containers"] == 1
    assert 0 < job["scaledown_window"] <= 60
    assert job["volumes"] == {"/models": module.weights} and module.weights.name == "astrid-r18-h3av-weights"
    check = recorded["check_job"][0]
    assert "gpu" not in check and check["image"] is job["image"]
    # The check is bounded by its own decoration: its startup and its call, then the host's deadline.
    assert check["timeout"] == 180 and check["startup_timeout"] == modal_worker.CHECK_STARTUP_TIMEOUT_S
    assert check["retries"] == 0 and check["min_containers"] == 0 and check["max_containers"] == 1
    assert check["volumes"] == job["volumes"]


def test_the_model_sync_is_cpu_only_and_shares_the_pinned_image_and_volume(monkeypatch):
    module, recorded = load_deployable(monkeypatch)
    assert sorted(recorded) == ["check_job", "run_job", "sync_models"]
    sync = recorded["sync_models"][0]
    assert "gpu" not in sync  # a checkpoint download never holds a GPU
    assert sync["cpu"] == modal_worker.SYNC_CPU == 2.0
    assert sync["memory"] == modal_worker.SYNC_MEMORY_MIB == 4096
    assert sync["timeout"] == modal_worker.SYNC_TIMEOUT_S == 1800
    assert sync["retries"] == 0 and sync["min_containers"] == 0 and sync["max_containers"] == 1
    assert sync["scaledown_window"] == modal_worker.SCALEDOWN_WINDOW_S == 2
    assert sync["image"] is recorded["run_job"][0]["image"]
    assert sync["volumes"] == {"/models": module.weights}
    assert modal_worker.SYNC_FUNCTION == "sync_models"
    # Modal addresses a function by its name, so the deployed entrypoint *is* the module's own:
    # a refusal wrapper published under an alias would be resolved away inside the container.
    assert recorded["run_job"][1] is module.run_job_entrypoint is module.run_job
    assert recorded["run_job"][1].__name__ == modal_worker.JOB_FUNCTION == "run_job"


def test_the_image_is_the_recipe_the_pods_build():
    """One engine, one image: the ``linux-x86_64-cu130`` recipe is what the app installs."""
    assert modal_worker.PLATFORM == "linux-x86_64-cu130"
    recipe = modal_worker.image_recipe()
    assert recipe["base_python"] == "3.12" and recipe["apt"] == ["git", "ffmpeg"]
    assert recipe["torch"] == {"version": "2.10.0+cu130",
                               "index_url": "https://download.pytorch.org/whl/cu130",
                               "packages": ["torchvision==0.25.0+cu130", "torchaudio==2.10.0+cu130"]}
    assert recipe["comfyui"]["revision"] == "6bfaacc67c2103481e5f0c84d75257cd0581d86a"
    assert [node["name"] for node in recipe["custom_nodes"]] == [
        "ComfyUI-H3-Motion-Context-MultiRef", "ComfyUI-VideoHelperSuite", "ComfyUI-HunyuanVideo_Foley",
        "ComfyUI-QwenTTS", "ComfyUI-Whisper"]
    assert all(len(node["revision"]) == 40 for node in recipe["custom_nodes"])
    # The packages the engine's nodes import come from the recipe's own packaged lock, not a second pin.
    assert recipe["comfy_packages"] == ["comfy-kitchen==0.2.35", "comfy-aimdo==0.5.5"]
    # The engine keeps its own flags; the loopback transport and the model mount are the seal's.
    assert recipe["start_flags"] == ["--use-ck-attention", "--disable-comfy-compiler"]
    commands = modal_worker.engine_commands(recipe)
    assert commands[0] == (f"git clone {recipe['comfyui']['repository']} /comfy"
                           f" && git -C /comfy checkout {recipe['comfyui']['revision']}")
    assert [command for command in commands if command.startswith("git clone")] == (
        [commands[0]] + [f"git clone {node['repository']} /comfy/custom_nodes/{node['name']}"
                         f" && git -C /comfy/custom_nodes/{node['name']} checkout {node['revision']}"
                         for node in recipe["custom_nodes"]])
    assert sum("requirements.txt" in command for command in commands) == 1 + len(recipe["custom_nodes"])
    # #6120: the projection is the recipe's own data — the lock's ``name==version`` lines, and the
    # versions its final wheels pin (whose lock entry is a URL, not a ``==`` pin) — and every
    # install in the image is constrained to it.
    lock = (REPO_ROOT / "astrid/packs/runpod/requirements.linux-cu130.lock").read_text(encoding="utf-8")
    pinned = dict(re.findall(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\\]+)", lock, re.MULTILINE))
    wheels = {wheel["name"]: wheel["version"] for wheel in json.loads(
        (REPO_ROOT / "astrid/packs/runpod/recipe.linux-cu130.json").read_text(encoding="utf-8")
    )["environments"][0]["final_wheels"]}
    assert recipe["protected_packages"] == [f"{name}=={wheels.get(name) or pinned[name]}" for name in (
        "comfy-aimdo", "comfy-kitchen", "numpy", "protobuf", "torch", "torchaudio",
        "torchvision", "transformers")]
    assert set(recipe["protected_packages"]) >= {"numpy==2.5.4", "protobuf==3.19.6",
                                                 "transformers==5.22.1", "torch==2.10.0+cu130"}
    assert all(f"-c {modal_worker.CONSTRAINTS_PATH}" in command
               for command in commands if "pip install" in command)
    # #6726: the engine is its own venv, so every install here runs its interpreter — never the
    # ``pip`` on ``PATH``, which is Modal's base one.
    assert all(f"{modal_worker.ENGINE_PYTHON} -m pip install" in command
               for command in commands if "pip install" in command)
    # #6120 (M-3): the recipe's four patches travel with the image, in the recipe's own order.
    assert [[patch["source"], patch["path"]] for patch in recipe["source_patches"]] == [
        ["comfyui-qwentts", "qwen_tts/core/models/modeling_qwen3_tts.py"],
        ["comfyui-qwentts", "qwen_tts/core/tokenizer_12hz/modeling_qwen3_tts_tokenizer_v2.py"],
        ["comfyui-qwentts", "qwen_tts/core/models/configuration_qwen3_tts.py"],
        ["comfyui-whisper", "apply_whisper.py"]]
    assert all(set(patch) == {"source", "path", "sha256_before", "sha256_after", "replacement"}
               for patch in recipe["source_patches"])
    assert recipe["source_roots"]["comfyui-whisper"] == "/comfy/custom_nodes/ComfyUI-Whisper"
    assert recipe["source_roots"]["comfyui"] == "/comfy"


def test_the_vibecomfy_checkout_is_the_pr_240_head_the_plan_names():
    """The image's VibeComfy source is the revision the VibeComfy pin names, as the Runtime's is its lock."""
    lock = json.loads((REPO_ROOT / "runtime.lock.json").read_text(encoding="utf-8"))
    pins = json.loads(
        (REPO_ROOT / "astrid/packs/vibecomfy/pins.json").read_text(encoding="utf-8"))
    vibecomfy = pins["sources"]["vibecomfy"]["revision"]
    assert vibecomfy == VIBECOMFY_ENGINE_REVISION
    commands = modal_worker.astrid_commands()
    assert [command for command in commands if "VibeComfy" in command] == [
        f"git clone https://github.com/banodoco/VibeComfy {modal_worker.VIBECOMFY_ROOT}"
        f" && git -C {modal_worker.VIBECOMFY_ROOT} checkout {vibecomfy}"]
    assert f"checkout {lock['source_commit']}" in commands[0]
    # Neither revision is a literal in the product path: both come from their pins.
    product = (PACK / "modal_worker.py").read_text(encoding="utf-8")
    assert not re.search(r"\b[0-9a-f]{40}\b", product)


def test_the_base_interpreter_installs_the_agent_sources_it_imports_and_no_lock_beside_them():
    """#6726: the interpreter Modal imports this module with gets the Agent's sources, unpinned.

    ``modal_worker`` imports ``astrid.core``, which imports ``runtime_protocol`` out of the Runtime
    source tree at module scope. An image that installed the Agent for the engine alone therefore
    built, deployed and then crash-looped every container on ``ModuleNotFoundError: No module named
    'runtime_protocol'`` before it could run a line. What the base interpreter must never get is the
    recipe lock's pins: the same install under ``-c`` is what put the lock's ``protobuf==3.19.6``
    over Modal's own and broke the boot in the first place.
    """
    runtime = modal_worker.RUNTIME_ROOT
    sources = f"{runtime} {runtime}/packages/python"
    installs = [command for command in modal_worker.astrid_commands()
                if "pip install" in command and "VibeComfy" not in command]

    assert len(installs) == 1
    # The base interpreter's own ``python``, beside the engine's — never ``-c`` on either.
    assert f"python -m pip install --no-deps {sources}" in installs[0]
    assert f"{modal_worker.ENGINE_PYTHON} -m pip install --no-deps {sources}" in installs[0]
    assert pinning.CONSTRAINTS_PATH not in installs[0]


def test_the_build_seals_the_baked_engine_the_run_reads_back():
    """The image's last build step records the engine facts every attempt reads back."""
    recipe = modal_worker.image_recipe()
    command = modal_worker.baked_manifest_command(recipe)
    assert command.startswith(f"mkdir -p /models /astrid-baked && {modal_worker.ENGINE_PYTHON} -c ")
    assert "\n" not in command
    assert modal_worker.BAKED_MANIFEST_PATH == "/astrid-baked/baked-engine.json"
    script = shlex.split(command)[shlex.split(command).index("-c") + 1]
    assert "write_baked_manifest" in script and modal_worker.BAKED_MANIFEST_PATH in script
    assert f"comfy_root=Path({modal_worker.COMFY_ROOT!r})" in script
    assert f"models_root=Path({modal_worker.MODELS_MOUNT!r})" in script
    assert f"platform={modal_worker.PLATFORM!r}" in script
    assert f"argv=[sys.executable, 'main.py', *{recipe['start_flags']!r}]" in script
    # The CPU check's own budget: its startup plus its call, then the host's stop deadline.
    assert modal_worker.CHECK_STARTUP_TIMEOUT_S == modal_worker.STARTUP_TIMEOUT_S == 180
    assert modal_worker.CHECK_BOUND_SECONDS == modal_worker.CHECK_STARTUP_TIMEOUT_S + modal_worker.CHECK_TIMEOUT_S
    assert modal_worker.CHECK_DEADLINE_SECONDS == 420 > modal_worker.CHECK_BOUND_SECONDS


def record_pip_installs(monkeypatch) -> list[tuple[tuple[str, ...], dict[str, str]]]:
    """Record every ``pip_install`` the image renders, host-side, without building anything."""
    installs: list[tuple[tuple[str, ...], dict[str, str]]] = []

    def pip_install(self, *requirements, **kwargs):
        installs.append((requirements, kwargs))
        return self

    monkeypatch.setattr(modal.Image, "pip_install", pip_install)
    return installs


def _rendered_run_commands() -> list[list[str]]:
    """The ``RUN`` batches ``worker_image`` renders, host-side, without building anything."""
    recorded: list[list[str]] = []

    def record(self, *commands, **kwargs):
        recorded.append(list(commands))
        return self

    original, modal.Image.run_commands = modal.Image.run_commands, record
    try:
        modal_worker.worker_image()
    finally:
        modal.Image.run_commands = original
    return recorded


def test_the_bake_step_names_a_container_interpreter_and_never_the_hosts(monkeypatch):
    """M2/#6726: the build step is a Dockerfile ``RUN``, and it is the engine's own interpreter."""
    monkeypatch.setattr(modal_worker.sys, "executable", "/Users/operator/.venv/bin/python")
    recorded = _rendered_run_commands()

    bake = f"{modal_worker.ENGINE_PYTHON} -m astrid.packs.cloud_tools.bake"
    assert modal_worker.bake_command() == bake
    assert [command for command in recorded[6] if "astrid.packs.cloud_tools.bake" in command] == [bake]
    assert not any("/Users/operator/.venv/bin/python" in command
                   for batch in recorded for command in batch)
    # ``bake`` boots ComfyUI with its own ``sys.executable``: running the step under
    # ``ENGINE_PYTHON`` is what captures the engine's interpreter rather than the base one.
    assert f"{modal_worker.ENGINE_PYTHON} -m astrid.packs.cloud_tools.bake" == bake
    # The script is quoted as data rather than resolved on the host: it runs *inside* the container,
    # where ``sys.executable`` is the interpreter the step was started with. That step names
    # ``ENGINE_PYTHON``, so the manifest records the engine's own interpreter and not Modal's base
    # one, which holds none of ComfyUI's packages (#6726: preparation starts the engine it names).
    manifest_command = modal_worker.baked_manifest_command(modal_worker.image_recipe())
    assert manifest_command.startswith(
        f"mkdir -p /models /astrid-baked && {modal_worker.ENGINE_PYTHON} -c ")
    assert "argv=[sys.executable, 'main.py'" in shlex.split(manifest_command)[-1]
    # ``bake`` boots the engine with its own ``sys.executable``, and preparation starts whatever
    # interpreter the manifest names: the two steps must be the one interpreter the image's ComfyUI
    # was installed into, or the engine a call starts is not the engine the image sealed.
    tokens = shlex.split(manifest_command)
    assert tokens[tokens.index("-c") - 1] == shlex.split(bake)[0] == modal_worker.ENGINE_PYTHON


def test_the_engine_is_its_own_venv_and_modal_s_base_interpreter_is_never_a_target(monkeypatch):
    """#6726: the recipe's ``protobuf==3.19.6`` lives in the engine's venv, and nowhere else.

    ``modal.Image.pip_install`` renders ``python -m pip install`` — Modal's base interpreter, the
    one whose ``protobuf`` the SDK's ``modal_proto.api_pb2`` is imported with when a container
    starts. Every engine layer is therefore rendered against ``ENGINE_PYTHON``, and the base
    interpreter is asked for the Agent's runtime requirements only, unconstrained.
    """
    recipe = modal_worker.image_recipe()
    assert modal_worker.ENGINE_VENV == "/opt/astrid-engine-venv"
    assert modal_worker.ENGINE_PYTHON == f"{modal_worker.ENGINE_VENV}/bin/python"
    # The pin that crashed the container is still the recipe's: this is an isolation fix, not a pin one.
    assert "protobuf==3.19.6" in recipe["protected_packages"]

    venv = modal_worker.engine_venv_command()
    assert venv == f"python -m venv {modal_worker.ENGINE_VENV}"
    # No ``--system-site-packages``: the venv starts empty, so the engine's protobuf cannot escape
    # into Modal's base interpreter and the base's protobuf cannot leak into the engine's run.
    assert "--system-site-packages" not in venv

    installs = record_pip_installs(monkeypatch)
    recorded = _rendered_run_commands()
    torch = recipe["torch"]
    assert recorded[0] == [venv]
    # The recipe's own wheel layers, exactly as ``pip_install`` rendered them — sorted requirements,
    # the recipe's index — but run by the engine's interpreter.
    wheel_layer = f"{modal_worker.ENGINE_PYTHON} -m pip install " + " ".join(
        sorted([f"torch=={torch['version']}", *torch["packages"]])) + f" --index-url {torch['index_url']}"
    assert recorded[1] == [wheel_layer]
    assert wheel_layer.split(" ")[4:7] == sorted([f"torch=={torch['version']}", *torch["packages"]])
    assert recorded[2] == [f"{modal_worker.ENGINE_PYTHON} -m pip install "
                           + " ".join(sorted(recipe["comfy_packages"]))]
    # No rendered step is left to whatever ``pip`` the base image has on ``PATH``.
    assert not any(command.startswith("pip install")
                   for batch in recorded for command in batch)
    # The base interpreter's only install is the Agent's own runtime requirements, and it carries no
    # engine constraint: with ``-c`` it would install the lock's ``protobuf==3.19.6`` over Modal's.
    assert len(installs) == 1
    assert installs[0][1] == {}
    # The engine's copy of those requirements *is* constrained, so nothing they pull can move a pin.
    assert f"-c {pinning.CONSTRAINTS_PATH}" in recorded[4][0]
    assert recorded[4][0].startswith(modal_worker.ENGINE_PYTHON)


def test_the_run_subprocess_is_the_engines_interpreter_with_the_engines_path(tmp_path, monkeypatch):
    """#6726: one job runs under ``ENGINE_PYTHON``, with the engine's ``bin`` first.

    ``sys.executable`` here is Modal's *base* interpreter — the one this module is imported with —
    so the run has to name the engine's explicitly, and must not inherit the package paths Modal
    injects into the base process: a node resolving its dependencies out of the base interpreter's
    site-packages is exactly the drift the venv exists to stop.
    """
    root = tmp_path / "job"
    root.mkdir()
    staged = {"job": {}, "worker_sha256": "sha256:" + "a" * 64}

    argv = modal_worker.generation_argv({"entry": "video", "mode": "draft"}, root=root)
    assert argv[:4] == [modal_worker.ENGINE_PYTHON, "-m", "astrid", "generate"]
    assert argv[4] == "video" and argv[argv.index("--job") + 1] == str(root / "job.json")
    assert argv[-2:] == ["--mode", "draft"]
    # The base interpreter is what runs this module; it is never what runs the job.
    assert sys.executable not in argv

    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin:/bin")
    monkeypatch.setenv("PYTHONPATH", "/pkg/modal:/pkg/synchronicity")
    monkeypatch.setenv("ASTRID_INHERITED_FROM_THE_BASE", "1")
    environment = modal_worker.generation_env(staged, root=root)

    assert environment["PATH"] == f"{modal_worker.ENGINE_VENV}/bin:/usr/local/bin:/usr/bin:/bin"
    assert environment["PYTHONPATH"] == f"{modal_worker.AGENT_MOUNT}:{modal_worker.VIBECOMFY_ROOT}"
    assert "/pkg" not in environment["PYTHONPATH"]
    assert environment[modal_worker.PREPARATION_ENV] == modal_worker.BAKED
    assert environment[modal_worker.BAKED_MANIFEST_ENV] == modal_worker.BAKED_MANIFEST_PATH
    assert environment[MachineJob.WORKER_DIGEST_ENV] == staged["worker_sha256"]


def test_the_base_process_reports_the_sealed_build_and_never_its_own_metadata(tmp_path, monkeypatch):
    """#6726: the CPU preflight runs on Modal's base interpreter, which holds no engine package.

    Every engine fact it reports — the manifest seal, the projection seal, the attested build
    identity — is read back from the bytes the image sealed under ``/astrid-baked``. Resolving any
    of them from this interpreter's own distributions would describe the base image rather than the
    engine, and the base image is precisely where the engine's ``protobuf==3.19.6`` must never be.
    """
    import importlib.metadata

    baked = _baked_dir(tmp_path / "astrid-baked", {"LoadImage": {"input": {"required": {}}}})
    identity = modal_worker.image_build_identity(modal_worker.image_recipe())
    (baked / PurePosixPath(modal_worker.DEPLOYMENT_MANIFEST_PATH).name).write_text(
        json.dumps({"schema": modal_worker.DEPLOYMENT_SCHEMA, "build_identity": identity}),
        encoding="utf-8")

    def refuse(*args, **kwargs):  # pragma: no cover - the assertion is that it is never called
        raise AssertionError("the base process resolved an engine package from its own metadata")

    monkeypatch.setattr(importlib.metadata, "version", refuse)
    monkeypatch.setattr(importlib.metadata, "distribution", refuse)
    monkeypatch.setattr(importlib.metadata, "packages_distributions", refuse)

    payload = json.dumps({"schema": modal_worker.PAYLOAD_SCHEMA, "job": {}, "files": {}}).encode("utf-8")
    report = modal_worker.check_report(payload, baked_dir=baked)
    assert report["object_info_sha256"] == read_baked_manifest(
        baked / MANIFEST_NAME)["object_info_sha256"]
    assert report["baked_manifest_sha256"] == _engine_seal(baked)

    pin = {modal_worker.DEPLOYMENT_PIN_KEY: {"build_identity": identity,
                                             "baked_manifest_sha256": _engine_seal(baked),
                                             "object_info_sha256": report["object_info_sha256"]}}
    attested = modal_worker.attest_deployment(pin, baked_dir=baked, gpu_device="L40S")
    assert attested["gpu"] == "L40S" and attested["build_identity"] == identity
    # The one thing the base interpreter does read about itself is its own GPU, at run time.
    assert modal_worker.report_seals(report) == {
        "baked_manifest_sha256": _engine_seal(baked),
        "object_info_sha256": report["object_info_sha256"]}


def test_the_worker_image_installs_patches_verifies_then_seals_and_bakes():
    """The image's order: the engine's venv, its layers, the Agent's, the patch, the gate, the bake."""
    recipe = modal_worker.image_recipe()
    recorded = _rendered_run_commands()
    dependencies = recorded[4][0]

    assert recorded == [
        [modal_worker.engine_venv_command()],
        [modal_worker.engine_pip_command(f"torch=={recipe['torch']['version']}",
                                         *recipe["torch"]["packages"],
                                         index_url=recipe["torch"]["index_url"])],
        [modal_worker.engine_pip_command(*recipe["comfy_packages"])],
        [modal_worker.constraints_command(recipe), *modal_worker.engine_commands(recipe),
         *modal_worker.astrid_commands()],
        [dependencies],
        [modal_worker.source_patch_command(recipe), modal_worker.verify_pins_command(recipe)],
        [modal_worker.baked_manifest_command(recipe), modal_worker.bake_command()],
        [modal_worker.deployment_manifest_command(recipe, None)]]
    assert all("\n" not in command for batch in recorded for command in batch)
    # The Agent's requirements are installed into the engine's interpreter, under the recipe's lock.
    assert dependencies.startswith(f"{modal_worker.ENGINE_PYTHON} -m pip install ")
    assert dependencies.endswith(f" -c {pinning.CONSTRAINTS_PATH}")


def test_the_agent_install_keeps_the_recipes_lock_and_drops_the_hosts_own_dependencies(monkeypatch):
    """The Agent layer installs the project's runtime requirements under the recipe's own lock.

    ``fastapi[all]`` and both ``runpod`` markers belong to the host: the container reaches the
    engine over HTTP from outside and never runs the host, so installing them only re-resolved pins
    the engine already owns. Every other requirement travels with its markers and extras intact, and
    the install is constrained by the recipe's lock, so nothing it pulls can move a pinned package.
    """
    import importlib.metadata

    metadata = [
        "fastapi[all]>=0.141.1",
        'runpod>=1.10.1,<1.11; sys_platform == "darwin" and platform_machine == "x86_64"',
        'runpod>=1.12,<2; sys_platform != "darwin" or platform_machine != "x86_64"',
        "runpod-lifecycle @ git+https://github.com/banodoco/runpod-lifecycle.git@f96b87bf",
        "pillow>=10.4",
        'numpy>=2; python_version >= "3.12"',
        'fonttools[woff]>=4.0; extra == "dev"',
    ]
    listed = importlib.metadata.requires
    monkeypatch.setattr(importlib.metadata, "requires",
                        lambda name: metadata if name == "astrid" else listed(name))
    installs = record_pip_installs(monkeypatch)

    modal_worker.worker_image()

    requirements, options = installs[-1]
    assert [Requirement(requirement).name for requirement in requirements] == [
        "runpod-lifecycle", "pillow", "numpy"]
    # #6726: the base interpreter's install is *unconstrained*, and it is the only ``pip_install``
    # the image renders: ``-c`` here is what installed the engine's ``protobuf==3.19.6`` over
    # Modal's own and left the container unable to import ``modal_proto.api_pb2``.
    assert options == {} and len(installs) == 1
    # The engine's layers are the recipe's own, rendered for the engine's interpreter: torch keeps
    # the index the recipe pins and the engine's packages are installed as the recipe declares them.
    recipe = modal_worker.image_recipe()
    torch_pins = sorted([f"torch=={recipe['torch']['version']}", *recipe["torch"]["packages"]])
    assert modal_worker.engine_pip_command(f"torch=={recipe['torch']['version']}",
                                           *recipe["torch"]["packages"],
                                           index_url=recipe["torch"]["index_url"]) == (
        f"{modal_worker.ENGINE_PYTHON} -m pip install {' '.join(torch_pins)}"
        f" --index-url {recipe['torch']['index_url']}")
    assert modal_worker.engine_pip_command(*recipe["comfy_packages"]) == (
        f"{modal_worker.ENGINE_PYTHON} -m pip install {' '.join(sorted(recipe['comfy_packages']))}")


def test_the_image_applies_the_recipes_patches_by_digest_in_the_recipes_order(tmp_path):
    """M4/#6120 M-3: the recipe's patches reach the container, in order, and drift fails closed."""
    recipe = modal_worker.image_recipe()
    roots = {name: str(tmp_path / name) for name in recipe["source_roots"]}
    # Stand in for the pinned revision: the applier judges a file by its two digests alone.
    patches = []
    for patch in recipe["source_patches"]:
        target = Path(roots[patch["source"]], patch["path"])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(f"the pinned revision of {patch['path']}\n".encode("utf-8"))
        patches.append({**patch,
                        "sha256_before": hashlib.sha256(target.read_bytes()).hexdigest()})

    assert pinning.apply_source_patches(patches, roots) == [
        f"{patch['source']}:{patch['path']}" for patch in patches]
    for patch in patches:
        written = Path(roots[patch["source"]], patch["path"]).read_bytes()
        assert written == (REPO_ROOT / "astrid" / patch["replacement"]).read_bytes()
        assert hashlib.sha256(written).hexdigest() == patch["sha256_after"]
    # A file holding neither its pre- nor its post-patch bytes is a build failure, not a warning.
    drifted = Path(roots[patches[0]["source"]], patches[0]["path"])
    drifted.write_bytes(b"a revision this patch was not written for\n")
    with pytest.raises(pinning.PinRefusal, match="did not check out the revision"):
        pinning.apply_source_patches(patches, roots)
    drifted.unlink()
    with pytest.raises(pinning.PinRefusal, match="holds nothing"):
        pinning.apply_source_patches(patches, roots)
    # A replacement whose packaged bytes are not the ones the recipe seals is refused, unwritten: the
    # tree is left exactly as the previous run left it.
    with pytest.raises(pinning.PinRefusal, match="not its pinned sha256_after"):
        pinning.apply_source_patches([{**patches[1], "sha256_after": "0" * 64}], roots)
    assert (Path(roots[patches[1]["source"]], patches[1]["path"]).read_bytes()
            == (REPO_ROOT / "astrid" / patches[1]["replacement"]).read_bytes())
    # A patch naming a source this image does not install never reaches a deploy at all.
    with pytest.raises(modal_worker.WorkerRefusal, match="which the image does not install"):
        modal_worker._source_patch(
            SimpleNamespace(source="comfyui-somewhere-else", path="x.py", sha256_before="a" * 64,
                            sha256_after="b" * 64, replacement="packs/runpod/patches/x.txt"),
            recipe["source_roots"])


def test_the_image_writes_the_locks_constraints_and_verifies_them_before_the_seal(tmp_path):
    """M4: the constraints file is the lock's pins, and the container-side gate refuses any other."""
    recipe = modal_worker.image_recipe()
    constraints = tmp_path / "astrid-constraints.txt"
    command = modal_worker.constraints_command(recipe)
    argv = shlex.split(command)
    assert len(argv) == 3 and argv[:2] == ["python", "-c"]
    # It is the image's *first* step, running before ``add_local_python_source`` copies the Agent
    # in, so the script is standard library only: no part of it may import ``astrid``.
    assert "import astrid" not in argv[2] and "from astrid" not in argv[2]
    assert "astrid.packs" not in argv[2]
    # Run it as that layer really does — an isolated interpreter with no site packages, no astrid
    # source and an empty environment — after proving ``import astrid`` cannot succeed there.
    isolated = {"PYTHONDONTWRITEBYTECODE": "1"}
    assert subprocess.run([sys.executable, "-I", "-S", "-c", "import astrid"], cwd=tmp_path,
                          env=isolated, capture_output=True).returncode != 0
    script = argv[2].replace(modal_worker.CONSTRAINTS_PATH, str(constraints))
    assert script != argv[2], "the step must name the constraints path it intends to write"
    subprocess.run([sys.executable, "-I", "-S", "-c", script], check=True, cwd=tmp_path,
                   env=isolated)

    # Byte for byte the rows the pin engine writes for the same recipe, in the recipe's own order.
    assert constraints.read_text(encoding="utf-8") == pinning.write_constraints(
        tmp_path / "expected.txt", recipe["protected_packages"])
    assert pinning.read_constraints(constraints) == recipe["protected_packages"]
    # The gate reads the versions this interpreter really holds, so it is exercised for real here.
    assert pinning.verify_versions([f"pytest=={pytest.__version__}"]) == {"pytest": pytest.__version__}
    with pytest.raises(pinning.PinRefusal, match="not the recipe's pinned"):
        pinning.verify_versions(["pytest==0.0.1"])
    with pytest.raises(pinning.PinRefusal, match="holds no astrid-no-such-distribution"):
        pinning.verify_versions(["astrid-no-such-distribution==1.0.0"])
    # The rendered steps are one line each, and they run exactly the gate and the writes exercised
    # above: the recipe's rows travel to the container as literal data.
    verify = modal_worker.verify_pins_command(recipe)
    assert all(pin in verify for pin in recipe["protected_packages"])
    assert len(shlex.split(verify)) == 3
    # The gate runs on the engine's interpreter, which is the one the engine's packages were
    # installed into: the versions it reads back are the run's, not the base image's.
    assert shlex.split(verify)[:2] == [modal_worker.ENGINE_PYTHON, "-c"]
    patches = shlex.split(modal_worker.source_patch_command(recipe))[2]
    assert json.dumps(list(recipe["source_patches"]), sort_keys=True) in patches
    assert json.dumps(dict(recipe["source_roots"]), sort_keys=True) in patches


def test_the_bake_boots_the_engine_at_the_scratch_root_the_caller_named_and_keeps_it(monkeypatch,
                                                                                      tmp_path):
    """M3: the engine is booted at the scratch root it was given, and ``/models`` is only ever read."""
    models, scratch, baked = tmp_path / "models", tmp_path / "bake-models", tmp_path / "astrid-baked"
    models.mkdir()
    keeper = scratch / "hunyuan_foley" / "hunyuan_foley.safetensors"
    keeper.parent.mkdir(parents=True)
    keeper.write_bytes(b"a checkpoint the caller left in its own scratch root")
    asked: list = []

    def capture(**kwargs):
        asked.append(kwargs["models_root"])
        (scratch / "diffusion_models").mkdir(parents=True, exist_ok=True)
        return OBJECT_INFO

    monkeypatch.setattr(bake, "MODELS_MOUNT", str(models))
    monkeypatch.setattr(bake, "capture_object_info", capture)

    assert bake.main(destination=baked, models_root=scratch) == 0
    # The engine is booted at the build's own scratch root, never at the mount the Volume covers...
    assert asked == [str(scratch)]
    # ...the mount point is left exactly as the runtime finds it...
    assert sorted(models.iterdir()) == []
    assert (baked / OBJECT_INFO_NAME).is_file() and (baked / MANIFEST_NAME).is_file()
    assert models.is_dir()  # the mount point itself is the runtime's; the build never removes it
    # ...and a directory the build did not create is still there, file for file: it is not the
    # build's to remove, however much engine scratch is under it.
    assert keeper.read_bytes() == b"a checkpoint the caller left in its own scratch root"
    assert sorted(entry.name for entry in scratch.iterdir()) == ["diffusion_models", "hunyuan_foley"]

    # A model an operator put under the mount point is not the build's to delete: the bake refuses,
    # and the model is still there, byte for byte, when it has.
    model = models / "hunyuan_foley" / "hunyuan_foley.safetensors"
    model.parent.mkdir()
    model.write_bytes(b"a real model nobody asked the build to touch")
    with pytest.raises(RuntimeError, match="found hunyuan_foley inside"):
        bake.main(destination=baked, models_root=scratch)
    assert model.read_bytes() == b"a real model nobody asked the build to touch"
    assert sorted(entry.name for entry in models.iterdir()) == ["hunyuan_foley"]
    with pytest.raises(RuntimeError, match="found hunyuan_foley inside"):
        bake.assert_empty_mountpoint(models)
    assert model.is_file()
    # The mount point is not a scratch root either: a bake pointed at it refuses before it starts.
    with pytest.raises(RuntimeError, match="is mounted over"):
        bake.scratch_models_root(models)


def test_a_bake_with_no_scratch_root_named_removes_only_the_directory_it_made_itself(
        monkeypatch, tmp_path):
    """A pre-existing scratch directory — the legacy fixed path included — is never the build's."""
    models, baked = tmp_path / "models", tmp_path / "astrid-baked"
    models.mkdir()
    scratch_home = tmp_path / "temp"
    legacy = scratch_home / "astrid-bake-models"
    legacy_keeper = legacy / "hunyuan_foley" / "hunyuan_foley.safetensors"
    legacy_keeper.parent.mkdir(parents=True)
    legacy_keeper.write_bytes(b"a model a previous build left behind")
    neighbour = scratch_home / "astrid-bake-models-notes.txt"
    neighbour.write_bytes(b"an operator note beside it")
    asked: list = []

    def capture(**kwargs):
        root = Path(kwargs["models_root"])
        asked.append(root)
        # The engine creates its model folders the first time it boots, wherever it points.
        (root / "hunyuan_foley").mkdir(parents=True, exist_ok=True)
        return OBJECT_INFO

    monkeypatch.setattr(bake, "MODELS_MOUNT", str(models))
    monkeypatch.setattr(tempfile, "tempdir", str(scratch_home))
    monkeypatch.setattr(bake, "capture_object_info", capture)

    assert bake.main(destination=baked) == 0
    assert bake.main(destination=baked) == 0
    # Every invocation boots at a scratch directory of its own making, named for the build...
    assert len(asked) == 2 and len(set(asked)) == 2
    assert all(root.name.startswith(bake.SCRATCH_MODELS_PREFIX) for root in asked)
    assert all(root.parent == scratch_home for root in asked)
    # ...and removes exactly that directory, once it is done with it.
    assert [root.exists() for root in asked] == [False, False]
    # The directory the build used to hard-code, and everything beside it, is not the build's.
    assert legacy_keeper.read_bytes() == b"a model a previous build left behind"
    assert neighbour.read_bytes() == b"an operator note beside it"
    assert sorted(entry.name for entry in scratch_home.iterdir()) == [
        "astrid-bake-models", "astrid-bake-models-notes.txt"]
    assert sorted(models.iterdir()) == []


def test_a_populated_mount_point_refuses_before_the_engine_is_booted_and_keeps_it(monkeypatch,
                                                                                  tmp_path):
    """The mount is proved empty first: the refusal costs no boot and changes no entry."""
    models, baked = tmp_path / "models", tmp_path / "astrid-baked"
    model = models / "hunyuan_foley" / "hunyuan_foley.safetensors"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"a real model nobody asked the build to touch")
    boots: list = []

    def capture(**kwargs):
        boots.append(kwargs)
        return OBJECT_INFO

    monkeypatch.setattr(bake, "MODELS_MOUNT", str(models))
    monkeypatch.setattr(bake, "capture_object_info", capture)

    with pytest.raises(RuntimeError, match="found hunyuan_foley inside"):
        bake.main(destination=baked)

    assert boots == []  # nothing was booted: the mount was checked before the capture began
    assert model.read_bytes() == b"a real model nobody asked the build to touch"
    assert sorted(entry.name for entry in models.iterdir()) == ["hunyuan_foley"]
    assert not (baked / OBJECT_INFO_NAME).exists() and not (baked / MANIFEST_NAME).exists()


def test_a_mount_point_written_during_the_capture_refuses_and_keeps_what_it_found(monkeypatch,
                                                                                  tmp_path):
    """The mount is checked again after the capture, and nothing found there is deleted."""
    models, baked = tmp_path / "models", tmp_path / "astrid-baked"
    models.mkdir()
    intruder = models / "hunyuan_foley" / "hunyuan_foley.safetensors"

    def capture(**kwargs):
        # A custom node or the engine itself creating a folder under the mount the Volume covers.
        intruder.parent.mkdir(parents=True, exist_ok=True)
        intruder.write_bytes(b"written while the engine was up")
        return OBJECT_INFO

    monkeypatch.setattr(bake, "MODELS_MOUNT", str(models))
    monkeypatch.setattr(bake, "capture_object_info", capture)

    with pytest.raises(RuntimeError, match="found hunyuan_foley inside"):
        bake.main(destination=baked)

    assert intruder.read_bytes() == b"written while the engine was up"
    assert sorted(entry.name for entry in models.iterdir()) == ["hunyuan_foley"]


def test_the_worker_bundle_is_staged_from_the_admitted_files_only(tmp_path):
    """The image ships the pack directory; the worker stages exactly the files the manifest declares."""
    manifest = load_worker_manifest()
    assert modal_worker.PACK_ROOT == PACK
    bundle = modal_worker.stage_worker_bundle(tmp_path / "bundle-src", tmp_path / "bundle")
    assert sorted(path.name for path in (tmp_path / "bundle-src").iterdir()) == sorted(
        entry.path for entry in manifest.files.entries)
    assert bundle.destination == tmp_path / "bundle" and bundle.manifest == manifest
    verify_worker_bundle(bundle.destination, manifest)  # the admitted digests, reproduced


# -- a refusal crosses the deployed boundary as the versioned JSON envelope -------------------------


def test_a_refusal_crosses_the_boundary_as_the_versioned_json_envelope():
    """A class only the deployed module could rebuild would become Modal's deserialization failure."""

    def entrypoint():
        raise modal_worker.WorkerRefusal("the payload is not what the host admitted")

    wrapped = modal_worker._refusals(entrypoint)
    assert wrapped is not entrypoint and wrapped.__name__ == "entrypoint"
    assert modal_worker.REFUSAL_SCHEMA == "astrid.cloud_tools.refusal/v1"
    assert json.loads(wrapped()) == {"schema": modal_worker.REFUSAL_SCHEMA, "code": "worker_refusal",
                                     "message": "the payload is not what the host admitted"}


def test_an_unexpected_worker_failure_crosses_as_the_same_envelope():
    def entrypoint():
        raise KeyError("a worker bug, not a refusal")

    assert json.loads(modal_worker._refusals(entrypoint)()) == {
        "schema": modal_worker.REFUSAL_SCHEMA, "code": "worker_error",
        "message": "'a worker bug, not a refusal'"}


def test_only_a_versioned_envelope_is_read_as_a_refusal():
    assert modal_worker.refusal_message({"schema": modal_worker.RESULT_SCHEMA}) is None
    assert modal_worker.refusal_message(b"not json") is None
    assert modal_worker.refusal_message({"schema": modal_worker.REFUSAL_SCHEMA}) == "the worker refused the job"
    assert modal_worker.refusal_message(
        {"schema": modal_worker.REFUSAL_SCHEMA, "code": "worker_error", "message": "boom"}) == "boom"


def test_a_refused_call_is_published_as_the_workers_own_message_with_no_pickle_noise(setup, stub):  # noqa: F811
    s = setup
    stub.state = "succeeded"
    stub.result = json.dumps({"schema": modal_worker.REFUSAL_SCHEMA, "code": "worker_refusal",
                              "message": "generation outlived its 570s"}).encode("utf-8")
    with pytest.raises(MachineRunError, match="generation outlived its 570s") as caught:
        run(s)
    assert "deserializ" not in str(caught.value) and "pickle" not in str(caught.value)
    assert stub.maps == ["fu-job"]


def test_a_refused_cpu_check_is_a_machine_error_before_any_gpu_call(setup, stub):  # noqa: F811
    s = setup
    s.job = graph_job(s.job, s.job.scratch / "graph.json", {"1": {"class_type": "NopeLoader"}})
    stub.state = "succeeded"
    stub.result = json.dumps({"schema": modal_worker.REFUSAL_SCHEMA, "code": "worker_error",
                              "message": "the check cannot start ComfyUI"}).encode("utf-8")
    with pytest.raises(MachineRunError, match="the check cannot start ComfyUI"):
        s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    assert "fu-check" in stub.maps and "fu-job" not in stub.maps


# -- the device the container was really given, and the boundary a refusal crosses ------------------

DRIVER_SAYS_L40S = "NVIDIA L40S\n"
UUID_IN_THE_ENVIRONMENT = "GPU-0f3d9c1e-6f5a-4c1d-9b7e-2f1c8a4b6d10"


def _probe_processes(monkeypatch, *, driver, engine=None):
    """The container's own two processes, as the worker really runs them: the driver, then engine.

    Each answer is that process's stdout, the exception it raises, or a ``(returncode, stdout)``
    pair; ``None`` means the binary is not in the image at all.
    """
    seen = []

    def run(argv, **options):
        seen.append((list(argv), options))
        answer = engine if argv[0] == modal_worker.ENGINE_PYTHON else driver
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, tuple):
            code, out = answer
            return subprocess.CompletedProcess(argv, code, stdout=out, stderr="")
        if answer is None:
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        return subprocess.CompletedProcess(argv, 0, stdout=answer, stderr="")

    monkeypatch.setattr(modal_worker.subprocess, "run", run)
    return seen


def _sealed_l40s_deployment(tmp_path) -> tuple[Path, dict]:
    """One deployed image exactly as it seals itself, and the pin that approves precisely it."""
    baked = _baked_dir(tmp_path / "astrid-baked", OBJECT_INFO)
    identity = modal_worker.image_build_identity(modal_worker.image_recipe())
    (baked / PurePosixPath(modal_worker.DEPLOYMENT_MANIFEST_PATH).name).write_text(
        json.dumps({"schema": modal_worker.DEPLOYMENT_SCHEMA, "build_identity": identity}),
        encoding="utf-8")
    return baked, modal_worker.deployment_pin({
        "image_id": "im-approved", "build_identity": identity,
        "baked_manifest_sha256": _engine_seal(baked),
        "object_info_sha256": read_baked_manifest(baked / MANIFEST_NAME)["object_info_sha256"]})


def _pinned_job_payload(home: Path, pin: dict) -> bytes:
    """One admitted job as the host ships it: an empty file set and the pin it is bound to."""
    job = {"admission": {"file_sha256": {}}, modal_worker.DEPLOYMENT_PIN_KEY: pin}
    return json.dumps({"schema": modal_worker.PAYLOAD_SCHEMA, "root": str(home),
                       "worker_sha256": MachineJob.worker_digest(job), "job": job, "files": {}},
                      sort_keys=True).encode("utf-8")


def test_the_device_is_read_from_the_driver_even_when_the_scheduler_exposed_a_uuid(tmp_path, monkeypatch):
    """#6726: an environment variable names a UUID or an index, never the card the pin prices."""
    baked, pin = _sealed_l40s_deployment(tmp_path)
    monkeypatch.setenv("NVIDIA_VISIBLE_DEVICES", UUID_IN_THE_ENVIRONMENT)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    seen = _probe_processes(monkeypatch, driver=DRIVER_SAYS_L40S)

    assert modal_worker.runtime_gpu_device() == "NVIDIA L40S"
    attested = modal_worker.attest_deployment({modal_worker.DEPLOYMENT_PIN_KEY: pin}, baked_dir=baked)
    assert attested == {"build_identity": pin["build_identity"], "gpu": "L40S",
                        "object_info_sha256": pin["object_info_sha256"],
                        "baked_manifest_sha256": pin["baked_manifest_sha256"]}
    # The driver's own bounded answer is the whole detection — read once here and once inside the
    # attestation — and the engine interpreter is never asked at all.
    assert [(argv, options["timeout"]) for argv, options in seen] == [
        (list(modal_worker.GPU_NAME_PROBE), 15)] * 2
    assert modal_worker.GPU_NAME_PROBE == ("nvidia-smi", "--query-gpu=name", "--format=csv,noheader")
    assert UUID_IN_THE_ENVIRONMENT not in json.dumps(attested)


@pytest.mark.parametrize("driver", [
    None,                                                # the image carries no driver at all
    subprocess.TimeoutExpired("nvidia-smi", 15),         # a query that never answered
    (1, "nvidia-smi: no devices were found\n"),          # a driver that failed
    (0, ""),                                             # a driver that named nothing
    (0, "NVIDIA L40S\nNVIDIA L40S\n"),                   # two devices: not one name, so not a pin's
], ids=["missing", "hung", "failed", "silent", "ambiguous"])
def test_a_driver_that_cannot_name_one_device_hands_over_to_the_engines_own_torch(driver, tmp_path,
                                                                                  monkeypatch):
    baked, pin = _sealed_l40s_deployment(tmp_path)
    seen = _probe_processes(monkeypatch, driver=driver, engine=DRIVER_SAYS_L40S)

    assert modal_worker.runtime_gpu_device() == "NVIDIA L40S"
    assert modal_worker.attest_deployment({modal_worker.DEPLOYMENT_PIN_KEY: pin},
                                         baked_dir=baked)["gpu"] == "L40S"
    # Both probes, in order and each bounded: the read itself, then the attestation that gates the call.
    assert [(argv, options["timeout"]) for argv, options in seen] == [
        (list(modal_worker.GPU_NAME_PROBE), 15),
        ([modal_worker.ENGINE_PYTHON, "-c", modal_worker.GPU_TORCH_PROBE], 30)] * 2


def test_a_container_that_can_read_no_device_name_refuses_rather_than_naming_a_visibility_uuid(
        tmp_path, monkeypatch):
    """``None`` is a real value the pin must attest: no probe answered, so nothing may run."""
    baked, pin = _sealed_l40s_deployment(tmp_path)
    monkeypatch.setenv("NVIDIA_VISIBLE_DEVICES", UUID_IN_THE_ENVIRONMENT)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    _probe_processes(monkeypatch, driver=(0, ""), engine=(1, "Traceback\nRuntimeError: no CUDA GPUs"))

    assert modal_worker.runtime_gpu_device() is None
    with pytest.raises(modal_worker.WorkerRefusal, match="was given no GPU, not the pinned L40S") as caught:
        modal_worker.attest_deployment({modal_worker.DEPLOYMENT_PIN_KEY: pin}, baked_dir=baked)
    assert UUID_IN_THE_ENVIRONMENT not in str(caught.value)


def _refusal_that_crossed_the_rpc_boundary(tmp_path, monkeypatch) -> bytes:
    """One placed call on the wrong card, read back from the name ``Modal`` resolves in the container."""
    baked, pin = _sealed_l40s_deployment(tmp_path)
    home = tmp_path / "job"
    monkeypatch.setattr(modal_worker, "JOB_ROOT", str(home))
    _probe_processes(monkeypatch, driver="NVIDIA H100\n")
    # The worker's own attestation reads the image it is baked into; here that is this test's seal.
    real_attest = modal_worker.attest_deployment
    monkeypatch.setattr(modal_worker, "attest_deployment",
                        lambda job, **kwargs: real_attest(job, **{"baked_dir": baked, **kwargs}))

    def no_work(*args, **kwargs):  # pragma: no cover - the assertion is that it is never reached
        raise AssertionError("no bundle staging or generation process may run on a refused call")

    monkeypatch.setattr(modal_worker, "stage_worker_bundle", no_work)
    monkeypatch.setattr(modal_worker.subprocess, "Popen", no_work)
    entrypoint = getattr(modal_worker, modal_worker.JOB_FUNCTION)
    assert entrypoint is modal_worker.run_job is modal_worker.run_job_entrypoint
    envelope = entrypoint(_pinned_job_payload(home, pin))
    assert isinstance(envelope, bytes)  # a refusal is bytes both sides parse, never a pickled class
    assert not (home / modal_worker.BUNDLE_NAME).exists()
    return envelope


def test_the_deployed_name_is_the_boundary_so_a_refusal_crosses_as_the_workers_own_text(tmp_path,
                                                                                        monkeypatch):
    """Modal resolves ``run_job`` by module and name: the boundary must be that name itself."""
    document = json.loads(_refusal_that_crossed_the_rpc_boundary(tmp_path, monkeypatch))
    assert document["schema"] == modal_worker.REFUSAL_SCHEMA
    assert document["code"] == "worker_refusal"
    assert "was given H100, not the pinned L40S" in document["message"]
    assert "refusing before any GPU work" in document["message"]


def _machine_module():
    """The shipped machine module, loaded by path the way the pack registry loads it."""
    path = PACK / "extensions" / "generation.machine" / "machine.py"
    spec = importlib.util.spec_from_file_location("astrid_modal_machine_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_refusal_that_reaches_the_machine_keeps_its_message_and_writes_no_outputs(tmp_path,
                                                                                    monkeypatch):
    """The host reads the worker's own words back and stages nothing from a refused call."""
    envelope = _refusal_that_crossed_the_rpc_boundary(tmp_path, monkeypatch)
    destination = tmp_path / "outputs"
    destination.mkdir()
    machine = _machine_module()
    with pytest.raises(MachineRunError, match=re.escape("was given H100, not the pinned L40S")) as caught:
        machine._publish(CallResult.of("fc-1", envelope), destination)
    assert "deserializ" not in str(caught.value) and "pickle" not in str(caught.value)
    assert list(destination.iterdir()) == []  # no output, and no manifest, was written


# -- the image ships the package the container imports -----------------------------------------------


def record_image_mounts(monkeypatch):
    """Record the local sources ``worker_image`` mounts, without deploying or building anything."""
    mounts = {"sources": [], "files": []}

    def python_source(self, *modules, copy=False, ignore=None):
        mounts["sources"].append((modules, ignore))
        return self

    def local_file(self, local_path, remote_path, copy=False):
        mounts["files"].append((Path(local_path), remote_path))
        return self

    monkeypatch.setattr(modal.Image, "add_local_python_source", python_source)
    monkeypatch.setattr(modal.Image, "add_local_file", local_file)
    return mounts


PACKAGE_IGNORE = ["**/__pycache__/**", "**/*.pyc", "**/*.pyo", "**/.pytest_cache/**"]


def mounted_paths(base, ignore):
    """The package-relative paths modal's own matcher keeps, the way its ``_MountDir`` walks them.

    ``add_local_python_source`` hands a list ``ignore`` to ``FilePatternMatcher`` and asks it about
    paths relative to the mounted package, so a file is in the container exactly when that matcher
    says no to its relative path.
    """
    matcher = NON_PYTHON_FILES if ignore is None else FilePatternMatcher(*ignore)
    return sorted(path.relative_to(base).as_posix() for path in Path(base).rglob("*")
                  if path.is_file() and not matcher(path.relative_to(base)))


def staged_container_root(tmp_path, mounts):
    """Materialise exactly the files the mounts put in the container, outside any checkout."""
    root = tmp_path / "container-root"
    for modules, ignore in mounts["sources"]:
        for module in modules:
            for relative in mounted_paths(REPO_ROOT / module, ignore):
                target = root / module / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(REPO_ROOT / module / relative, target)
    for local, remote in mounts["files"]:
        target = root / PurePosixPath(remote).relative_to("/root")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local, target)
    return root


def test_the_worker_image_ships_the_project_metadata_and_every_pack_resource(monkeypatch, tmp_path):
    mounts = record_image_mounts(monkeypatch)
    modal_worker.worker_image()
    assert mounts["files"] == [(REPO_ROOT / name, f"/root/{name}") for name in modal_worker.REPO_INPUTS]
    assert len(mounts["sources"]) == 1
    modules, ignore = mounts["sources"][0]
    assert modules == ("astrid",) and list(ignore) == PACKAGE_IGNORE
    root = staged_container_root(tmp_path, mounts)
    for name in modal_worker.REPO_INPUTS:
        assert (root / name).read_bytes() == (REPO_ROOT / name).read_bytes()
    pack = root / "astrid" / "packs" / "cloud_tools"
    assert sorted(path.name for path in pack.iterdir() if path.suffix != ".py") == [
        "docs", "extensions", "pack.yaml", "profiles", "worker-manifest.json"]
    assert not [path for path in root.rglob("*")
                if path.name in {"__pycache__", ".pytest_cache"} or path.suffix in {".pyc", ".pyo"}]


def test_the_mounted_package_keeps_its_resources_and_drops_every_cache_artifact(tmp_path):
    """The mount's ignore list: a staged ``.pyc`` shadows the source it was built from.

    A bytecode or cache file copied into the image is a copy of an older revision that Python still
    imports ahead of the file next to it, so the worker ran code nobody built; every other file the
    package holds, including the extensionless and non-``.py`` resources it reads at run time, stays.
    """
    package = tmp_path / "astrid"
    for relative in ["__init__.py", "__pycache__/__init__.cpython-312.pyc",
                     "packs/sample/__pycache__/pack.cpython-312.pyc", "packs/sample/worker.pyo",
                     "packs/sample/pack.yaml", "packs/sample/worker-manifest.json",
                     "packs/sample/docs/readme.md", "packs/sample/profiles/local.json",
                     ".pytest_cache/v/cache/nodeids", "runtime.lock.json", "packs/sample/nodes/asset"]:
        path = package / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"{relative}\n".encode("utf-8"))

    kept = mounted_paths(package, PACKAGE_IGNORE)

    assert kept == ["__init__.py", "packs/sample/docs/readme.md", "packs/sample/nodes/asset",
                    "packs/sample/pack.yaml", "packs/sample/profiles/local.json",
                    "packs/sample/worker-manifest.json", "runtime.lock.json"]
    matcher = FilePatternMatcher(*PACKAGE_IGNORE)
    assert [relative for relative in kept if matcher(Path(relative))] == []
    # The contrast is modal's default: it keeps only ``.py``, which is why the pack names its own
    # list instead of taking the default — the run time reads ``pack.yaml`` and the manifest.
    assert mounted_paths(package, None) == ["__init__.py"]


# The container has no installed ``astrid`` distribution: only the mounted sources. ``version.py``
# falls back to the project metadata, which is why the image mounts ``pyproject.toml``.
STAGED_IMPORT = """
import importlib.metadata as metadata
import pathlib
import sys

stage = pathlib.Path(sys.argv[1]).resolve()
metadata.version = lambda name: (_ for _ in ()).throw(metadata.PackageNotFoundError(name))
sys.meta_path[:] = [finder for finder in sys.meta_path if "__editable__" not in type(finder).__module__]
sys.path.insert(0, str(stage))
import astrid
import astrid.version
from astrid.packs.cloud_tools import modal_worker

print(pathlib.Path(astrid.__file__).resolve())
print(astrid.version.ASTRID_VERSION)
print(modal_worker.image_recipe()["base_python"])
print(",".join(modal_worker.REPO_INPUTS), modal_worker.CHECK_DEADLINE_S)
"""


def test_a_staged_worker_imports_and_reads_its_pack_data_without_the_checkout(monkeypatch, tmp_path):
    mounts = record_image_mounts(monkeypatch)
    modal_worker.worker_image()
    root = staged_container_root(tmp_path, mounts)
    done = subprocess.run([sys.executable, "-c", STAGED_IMPORT, str(root)],
                          capture_output=True, text=True, cwd=tmp_path, timeout=300)
    assert done.returncode == 0, done.stderr
    shown = done.stdout.split()
    assert shown[0] == str(root / "astrid" / "__init__.py")
    assert shown[1] == (REPO_ROOT / "pyproject.toml").read_text().split('version = "')[1].split('"')[0]
    assert shown[2] == "3.12"  # the pack's worker-manifest.json was read from the staged tree
    assert shown[3] == "pyproject.toml,runtime.lock.json" and int(shown[4]) > 0


# -- the CPU preflight has a finite client deadline ------------------------------------------------


class WedgedCheck:
    """A stalled CPU-check double: the call is spawned but never reports."""

    def __init__(self, error):
        self.seen = []
        self._error = error

    def get(self, timeout=None):
        self.seen.append(timeout)
        raise self._error


def test_a_stalled_cpu_check_times_out_with_a_clear_error_and_no_gpu_call():
    """The host's own deadline ends the wait, so a wedged check never reaches a paid call."""
    module = sys.modules[type(load_machine()._entry).__module__]
    assert 0 < modal_worker.CHECK_DEADLINE_S < float("inf")
    call = WedgedCheck(TimeoutError("the call did not report"))
    with pytest.raises(MachineRunError, match="did not report within 600s"):
        module.wait_for_check(call)
    assert call.seen == [modal_worker.CHECK_DEADLINE_S]


# -- the host approval issuer ----------------------------------------------------------------------------


def approval(**changes):
    record = dict(account_id="account", project_id="project", provider_binding="a" * 64,
                  request_sha256="b" * 64, expires_at=10_060, max_usd_micros=660_000,
                  compute_usd_micros=480_000, setup_usd_micros=150_000, storage_usd_micros=20_000,
                  transfer_usd_micros=10_000)
    record.update(changes)
    return record


@pytest.fixture
def issuer(tmp_path, monkeypatch):
    from astrid.core.generation import placement

    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(placement, "time", lambda: 10_000)
    return modal_worker.PaidCallIssuer(tmp_path), tmp_path


def test_the_issuers_approval_is_accepted_by_the_host(issuer):
    paid, root = issuer
    reference = paid.issue(approval())
    from astrid.core.generation.placement import PaidCallApproval

    accepted = PaidCallApproval.read(reference)
    assert accepted == PaidCallApproval(**approval())
    assert (root / "machine-attempts").stat().st_mode & 0o777 == 0o700
    for path in (root / "machine-attempts").iterdir():
        assert path.stat().st_mode & 0o777 == 0o600 and path.stat().st_nlink == 1
    assert sorted(p.name for p in (root / "machine-attempts").iterdir()) == sorted(
        [f"{'a' * 64}.account.json", f"{reference}.approval.json"])
    assert json.loads((root / "machine-attempts" / f"{reference}.approval.json").read_text()) == approval()


@pytest.mark.parametrize("changes, match", [
    ({"expires_at": 10_000}, "expired"),
    ({"max_usd_micros": 659_999}, "ceiling"),
    ({"compute_usd_micros": -1}, "cost bound"),
    ({"request_sha256": "short"}, "digest"),
])
def test_the_issuer_refuses_an_expired_or_over_ceiling_approval_before_writing(issuer, changes, match):
    paid, root = issuer
    with pytest.raises(ValueError, match=match):
        paid.issue(approval(**changes))
    assert not (root / "machine-attempts").exists() or list((root / "machine-attempts").iterdir()) == []


def test_the_host_refuses_a_foreign_or_altered_approval(issuer):
    paid, root = issuer
    from astrid.core.generation.placement import PaidCallApproval

    reference = paid.issue(approval())
    directory = root / "machine-attempts"
    # The current account moved to another binding: the approval is foreign to it.
    path = directory / f"{'a' * 64}.account.json"
    path.write_text(json.dumps({"account_id": "other"}))
    with pytest.raises(ValueError, match="current provider account"):
        PaidCallApproval.read(reference)
    path.write_text(json.dumps({"account_id": "account"}))
    # Bytes changed on disk: the digest the request carries no longer names the record.
    record = directory / f"{reference}.approval.json"
    record.write_text(json.dumps(approval(max_usd_micros=1)))
    with pytest.raises(ValueError):
        PaidCallApproval.read(reference)

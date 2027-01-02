"""The ``cloud_tools`` operator CLI: its four commands, offline and behind intercepted calls.

The real pinned SDK (``modal==1.7.0``) drives a recorded gRPC stand-in, so ``status`` is exercised
through the same public calls it makes in production — no credential, network, deployment or spend
is real — and ``deploy``/``sync-models`` are stopped at their own seam. Nothing here spends money.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import modal.client
import modal.exception
import modal_proto.api_pb2 as pb
import pytest

from astrid.packs.cloud_tools import cli, modal_worker, transport
from astrid.packs.cloud_tools.overlay import (
    load_overlay,
    overlay_code_digest,
    overlay_full_digest,
    overlay_from_requirements_plan,
)
from tests.packs.cloud_tools.test_overlay import requirements_plan

TOKEN_ID = "tok-id-0123456789"
TOKEN_SECRET = "tok-secret-abcdef"
DEPLOY_ARGV = ["modal", "deploy", "-e", "main", str(cli.WORKER)]
#: The pack directory, the ``astrid`` package it lives in, and the recipe it builds from.
PACK = Path(cli.__file__).resolve().parent
ASTRID = PACK.parents[1]
RECIPE = ASTRID / "packs" / "runpod" / "recipe.linux-cu130.json"
#: The two seals a deployment reports about itself: never derived here, only relayed.
SEALS = {"baked_manifest_sha256": "sha256:" + "b" * 64, "object_info_sha256": "sha256:" + "c" * 64}


# -- the stand-in for the SDK's control plane --------------------------------------------------------


class Rpc:
    """One endpoint on the stand-in: awaitable for unary calls, ``unary_stream`` for listings."""

    def __init__(self, stub: "Stub", name: str) -> None:
        self._stub, self._name = stub, name

    async def __call__(self, request, **_):
        self._stub.calls.append(self._name)
        return getattr(self._stub, f"_{self._name}")(request)

    def unary_stream(self, request):
        self._stub.calls.append(self._name)
        return getattr(self._stub, f"_{self._name}")(request)


class Stub:
    """The deployed worker as the SDK's RPCs report it: one app, some functions, one cache volume."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.present = {"run_job", "check_job"}
        self.deployed = True
        self.listed = True
        self.image_id = "im-approved"
        self.entries = [("diffusion_models", 12), ("vae", 4096)]

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return Rpc(self, name)

    def _function(self):
        function = pb.Function(image_id=self.image_id)
        function.resources.gpu_config.gpu_type = "L40S"
        function.resources.gpu_config.count = 1
        return function

    def _data(self):
        return pb.FunctionData(
            ranked_functions=[pb.FunctionData.RankedFunction(function=self._function())],
            timeout_secs=600,
            autoscaler_settings=pb.AutoscalerSettings(scaledown_window=2))

    def _FunctionGet(self, request):
        if not self.deployed or request.object_tag not in self.present:
            raise modal.exception.NotFoundError("Lookup failed for Function")
        return pb.FunctionGetResponse(function_id="fu-job",
                                      handle_metadata=pb.FunctionHandleMetadata(app_id="ap-1"),
                                      function=self._data())

    def _FunctionGetById(self, _request):
        return pb.FunctionGetByIdResponse(function=self._data())

    def _FunctionGetSchedulingParams(self, _request):
        return pb.FunctionGetSchedulingParamsResponse(
            autoscaler_configuration=pb.AutoscalerConfiguration(
                settings=pb.AutoscalerSettings(min_containers=0, max_containers=1,
                                               scaledown_window=2)))

    def _VolumeGetOrCreate(self, _request):
        return pb.VolumeGetOrCreateResponse(volume_id="vo-models")

    def _VolumeListFiles2(self, request):
        return self._generator(pb.VolumeListFiles2Response, request)

    def _VolumeListFiles(self, request):
        return self._generator(pb.VolumeListFilesResponse, request)

    async def _generator(self, response, _request):
        if not self.listed:
            raise modal.exception.NotFoundError("no such volume")
        yield response(entries=[pb.FileEntry(path=path, type=pb.FileEntry.DIRECTORY, size=size)
                                for path, size in self.entries])


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> Stub:
    """The pinned SDK, pointed at the stand-in, with one complete set of token credentials."""
    stand_in = Stub()
    client = modal.client._Client("https://fake.invalid", pb.CLIENT_TYPE_CLIENT, ("id", "secret"))
    client._control_plane_stub = stand_in
    monkeypatch.setattr(modal.client.Client, "from_credentials",
                        classmethod(lambda cls, token_id, token_secret: client))
    monkeypatch.setenv("MODAL_TOKEN_ID", TOKEN_ID)
    monkeypatch.setenv("MODAL_TOKEN_SECRET", TOKEN_SECRET)
    # The operator's own ``~/.modal.toml`` is never a source here: only the pair under test is.
    monkeypatch.setenv(transport.MODAL_CONFIG_ENV, "/nonexistent/astrid-modal.toml")
    return stand_in


@pytest.fixture
def plan_path(tmp_path: Path) -> Path:
    """One resolved Plan 90 plan on disk, wrapped as ``generate requirements --json`` writes it."""
    path = tmp_path / "requirements.json"
    path.write_text(json.dumps({"plan": requirements_plan()}), encoding="utf-8")
    return path


def run(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, dict, str, str]:
    """Run one command and return its status, its JSON envelope, its stdout and its stderr."""
    status = cli.main(argv)
    captured = capsys.readouterr()
    envelope = json.loads(captured.out) if captured.out.strip().startswith("{") else {}
    return status, envelope, captured.out, captured.err


# -- status ------------------------------------------------------------------------------------------


def test_status_reports_the_deployed_worker_and_never_a_credential(stub, capsys):
    status, payload, out, _ = run(capsys, ["status", "--json"])

    assert status == 0
    assert payload["deployed"] is True
    assert payload["app"] == cli.DEFAULT_APP and payload["environment"] == "main"
    assert payload["image_id"] == "im-approved"
    assert payload["gpus"] == [["L40S", 1]] and payload["timeout"] == 600
    assert payload["autoscaler"] == {"min_containers": 0, "max_containers": 1,
                                     "scaledown_window": 2, "buffer_containers": None}
    assert sorted(payload["functions"]) == ["check_job", "run_job"]
    assert payload["volume"]["listed"] is True and payload["volume"]["truncated"] is False
    assert payload["volume"]["entries"] == [{"path": "diffusion_models", "size": 12},
                                            {"path": "vae", "size": 4096}]
    assert payload["credentials"] == {
        "token_id": "present", "token_secret": "present",
        "provider_account_ref": transport.provider_account_ref(TOKEN_ID)}
    assert payload["notes"] == ["sync_models is not deployed in astrid-cloud-tools/main"]
    assert TOKEN_ID not in out and TOKEN_SECRET not in out
    assert payload["pricing"] == {"priced": False, "conservative_ceiling_usd_micros": None,
                                  "conservative_ceiling_usd": None, "max_run_seconds": 600}
    assert "FunctionGet" in stub.calls and "VolumeGetOrCreate" in stub.calls


def test_status_without_the_deployed_function_exits_two(stub, capsys):
    stub.deployed = False

    status, payload, _, err = run(capsys, ["status", "--json"])

    assert status == cli.EXIT_NOT_DEPLOYED == 2
    assert payload["ok"] is False and payload["error"]["code"] == "not_deployed"
    assert "run_job" in payload["error"]["message"]
    assert err == ""


def test_status_notes_any_function_the_app_does_not_hold(stub, capsys):
    stub.present = {"run_job"}

    status, payload, _, _ = run(capsys, ["status", "--json"])

    assert status == 0
    assert list(payload["functions"]) == ["run_job"]
    assert payload["notes"] == ["check_job is not deployed in astrid-cloud-tools/main",
                               "sync_models is not deployed in astrid-cloud-tools/main"]


def test_status_reports_an_unavailable_volume_listing_without_failing(stub, capsys):
    stub.listed = False

    status, payload, _, _ = run(capsys, ["status", "--json"])

    assert status == 0
    assert payload["volume"]["listed"] is False and payload["volume"]["entries"] == []
    assert "NotFoundError" in payload["volume"]["reason"]


def test_status_missing_credentials_refuses_before_any_call(stub, capsys, monkeypatch):
    monkeypatch.delenv("MODAL_TOKEN_ID")
    monkeypatch.delenv("MODAL_TOKEN_SECRET")

    status, payload, _, _ = run(capsys, ["status", "--json"])

    assert status == cli.EXIT_FAILED == 1
    assert payload["error"]["code"] == "credentials_missing"
    assert "MODAL_TOKEN_ID" in payload["error"]["message"]
    assert stub.calls == []


def test_status_missing_credentials_still_names_the_pin_price(stub, capsys, monkeypatch):
    """Step 1 of the cold-start path is 'is it priced?'; no credential may hide the static pin."""
    monkeypatch.delenv("MODAL_TOKEN_ID")
    monkeypatch.delenv("MODAL_TOKEN_SECRET")

    status, payload, _, _ = run(capsys, ["status", "--json"])

    assert status == cli.EXIT_FAILED == 1
    assert payload["error"]["code"] == "credentials_missing"
    assert payload["pricing"] == cli.deployment_pricing()
    assert payload["pricing"] == {"priced": False, "conservative_ceiling_usd_micros": None,
                                  "conservative_ceiling_usd": None, "max_run_seconds": 600}
    assert stub.calls == []


def test_status_human_prints_the_limits_and_names_no_secret(stub, capsys):
    status, _, out, _ = run(capsys, ["status"])

    assert status == 0
    assert f"app {cli.DEFAULT_APP} environment main: deployed" in out
    assert "scaledown 2s" in out
    assert "token id present, token secret present" in out
    assert TOKEN_ID not in out and TOKEN_SECRET not in out


def test_status_surfaces_a_priced_ceiling_from_the_shipped_pin(stub, monkeypatch, capsys):
    """A priced pin reports its own ceiling, in the envelope and in the human block."""
    pinned = {"priced": True, "conservative_ceiling_usd_micros": 660000,
              "conservative_ceiling_usd": 0.66, "max_run_seconds": 600}
    monkeypatch.setattr(cli, "_machine", lambda: SimpleNamespace(deployment_pricing=lambda: pinned))

    status, payload, _, _ = run(capsys, ["status", "--json"])
    assert status == 0 and payload["pricing"] == pinned

    status, _, out, _ = run(capsys, ["status"])
    assert status == 0 and "conservative ceiling $0.660000 for <=600s" in out


def test_status_human_names_the_unpriced_pin_until_an_operator_records_it(stub, capsys):
    status, _, out, _ = run(capsys, ["status"])

    assert status == 0
    assert "pricing: unpriced (operator pin required)" in out


# -- emit-overlay ------------------------------------------------------------------------------------


def test_emit_overlay_prints_the_overlay_and_its_two_digests(plan_path, capsys):
    status, _, out, err = run(capsys, ["emit-overlay", str(plan_path), "--name", "sam-exp1"])

    overlay = overlay_from_requirements_plan(requirements_plan(), name="sam-exp1")
    assert status == 0
    assert json.loads(out) == overlay
    assert f"code_digest: {overlay_code_digest(overlay)}" in err
    assert f"full_digest: {overlay_full_digest(overlay)}" in err


def test_emit_overlay_reads_the_plan_out_of_a_requirements_envelope(plan_path, tmp_path, capsys):
    bare = tmp_path / "plan.json"
    bare.write_text(json.dumps(requirements_plan()), encoding="utf-8")

    _, _, wrapped, _ = run(capsys, ["emit-overlay", str(plan_path), "--name", "sam-exp1"])
    _, _, unwrapped, _ = run(capsys, ["emit-overlay", str(bare), "--name", "sam-exp1"])

    assert json.loads(wrapped) == json.loads(unwrapped)


def test_emit_overlay_writes_out_a_file_and_refuses_to_clobber_it(plan_path, tmp_path, capsys):
    target = tmp_path / "overlay.json"

    status, _, out, _ = run(capsys, ["emit-overlay", str(plan_path), "--name", "sam-exp1",
                                     "--out", str(target)])
    assert status == 0 and out == ""
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["name"] == "sam-exp1"

    status, payload, _, _ = run(capsys, ["emit-overlay", str(plan_path), "--name", "sam-exp1",
                                         "--out", str(target), "--json"])
    assert status == cli.EXIT_FAILED and payload["error"]["code"] == "exists"
    assert json.loads(target.read_text(encoding="utf-8")) == written

    status, payload, _, _ = run(capsys, ["emit-overlay", str(plan_path), "--name", "sam-exp1",
                                         "--out", str(target), "--replace", "--json"])
    assert status == 0 and payload["out"] == str(target)
    assert payload["code_digest"] == overlay_code_digest(written)


def test_emit_overlay_json_envelope_carries_the_identity(plan_path, capsys):
    status, payload, _, err = run(capsys, ["emit-overlay", str(plan_path), "--name", "sam-exp1",
                                           "--json"])

    overlay = overlay_from_requirements_plan(requirements_plan(), name="sam-exp1")
    assert status == 0
    assert payload["overlay"] == overlay and payload["out"] is None
    assert payload["code_digest"] == overlay_code_digest(overlay)
    assert payload["full_digest"] == overlay_full_digest(overlay)
    assert err == ""


def test_emit_overlay_refuses_an_unresolved_plan(tmp_path, capsys):
    plan = requirements_plan(gaps=[{"code": "missing_sha256", "requirement": "some-model"}])
    path = tmp_path / "gaps.json"
    path.write_text(json.dumps(plan), encoding="utf-8")

    status, payload, _, _ = run(capsys, ["emit-overlay", str(path), "--name", "sam-exp1", "--json"])

    assert status == cli.EXIT_FAILED
    assert payload["error"]["code"] == "invalid_plan"
    assert "gaps remain" in payload["error"]["message"]


def test_emit_overlay_defaults_the_name_to_the_plans_own(plan_path, capsys):
    plan = requirements_plan()
    plan["name"] = "sam-exp1"
    named = plan_path.parent / "named.json"
    named.write_text(json.dumps(plan), encoding="utf-8")

    status, _, out, _ = run(capsys, ["emit-overlay", str(named)])

    assert status == 0 and json.loads(out)["name"] == "sam-exp1"


def test_emit_overlay_names_a_missing_plan_file(tmp_path, capsys):
    status, payload, _, _ = run(capsys, ["emit-overlay", str(tmp_path / "absent.json"), "--json"])

    assert status == cli.EXIT_FAILED and payload["error"]["code"] == "invalid_plan"
    assert "cannot read the plan" in payload["error"]["message"]


# -- deploy ------------------------------------------------------------------------------------------


@pytest.fixture
def refused_deploy(monkeypatch: pytest.MonkeyPatch) -> list:
    """A ``run_deploy`` that records the call and then fails the test that made it."""
    runs: list = []

    def record(command, environment):
        runs.append((command, environment))
        raise AssertionError("run_deploy must not be called")

    monkeypatch.setattr(cli, "run_deploy", record)
    return runs


def test_deploy_dry_run_prints_the_exact_command_and_calls_nothing(refused_deploy, capsys):
    status, payload, _, _ = run(capsys, ["deploy", "--overlay", "mozart-exp1", "--dry-run",
                                         "--json"])

    profile = load_overlay("mozart-exp1")
    assert status == 0
    assert payload["dry_run"] is True
    assert payload["argv"] == DEPLOY_ARGV
    assert payload["env"] == {"ASTRID_MODAL_OVERLAY": "mozart-exp1"}
    assert payload["overlay_name"] == "mozart-exp1"
    assert payload["code_digest"] == overlay_code_digest(profile)
    assert payload["full_digest"] == overlay_full_digest(profile)
    assert payload["image_id"] is None and payload["autoscaler"] is None
    assert refused_deploy == []


def test_deploy_dry_run_without_an_overlay_names_no_variable(refused_deploy, capsys):
    status, payload, _, _ = run(capsys, ["deploy", "--dry-run", "--json"])

    assert status == 0
    assert payload["overlay_name"] is None and payload["env"] == {}
    assert payload["argv"] == DEPLOY_ARGV


def test_deploy_dry_run_human_names_the_command_and_its_overlay(refused_deploy, capsys):
    status, _, out, _ = run(capsys, ["deploy", "--overlay", "mozart-exp1", "--env", "staging",
                                     "--dry-run"])

    assert status == 0
    assert f"modal deploy -e staging {cli.WORKER}" in out
    assert "ASTRID_MODAL_OVERLAY=mozart-exp1" in out
    assert "dry run: nothing was deployed" in out


def test_deploy_runs_the_command_and_reads_the_deployed_function(stub, monkeypatch, capsys):
    runs: list = []
    monkeypatch.setattr(cli, "run_deploy",
                        lambda command, environment: runs.append((command, environment)) or 0)
    monkeypatch.setattr(cli, "deployed_seals", lambda app, environment, *, client=None: SEALS)

    status, payload, _, _ = run(capsys, ["deploy", "--overlay", "mozart-exp1", "--json"])

    profile = load_overlay("mozart-exp1")
    assert status == 0
    assert [command for command, _ in runs] == [DEPLOY_ARGV]
    assert runs[0][1]["ASTRID_MODAL_OVERLAY"] == "mozart-exp1"
    assert payload == {"ok": True, "command": "deploy", "app": cli.DEFAULT_APP,
                       "environment": "main", "image_id": "im-approved",
                       "overlay_name": "mozart-exp1", "code_digest": overlay_code_digest(profile),
                       "full_digest": overlay_full_digest(profile),
                       "build_identity": payload["build_identity"], "seals": SEALS,
                       "credentials": {"token_id": "present", "token_secret": "present",
                                       "provider_account_ref": transport.provider_account_ref(TOKEN_ID)},
                       "autoscaler": {"min_containers": 0, "max_containers": 1,
                                      "scaledown_window": 2, "buffer_containers": None}}
    # The identity the deploy seals is the one a pin is filed under, and it is not the overlay's
    # name: it is the revision, the platform, the overlay's code digest and the GPU.
    assert payload["build_identity"]["overlay_code_digest"] == "sha256:" + overlay_code_digest(profile)
    recipe = RECIPE.read_text(encoding="utf-8")
    pins = json.loads((ASTRID / json.loads(recipe)["pins"]["path"]).read_text(encoding="utf-8"))
    assert payload["build_identity"]["base_engine_revision"] == pins["sources"]["comfyui"]["revision"]
    assert "tok-secret" not in json.dumps(payload)


def test_deploy_resolves_the_sdk_and_the_pair_before_it_runs_anything(capsys, monkeypatch):
    """M5: a machine with no pair is told before ``modal deploy`` runs — nothing is built or spent."""
    monkeypatch.setattr(cli, "run_deploy", lambda *args, **kwargs: pytest.fail("no deploy"))
    monkeypatch.setenv(transport.MODAL_CONFIG_ENV, "/nonexistent/astrid-modal.toml")
    monkeypatch.setenv("ASTRID_ENV_FILE", "/nonexistent/astrid.env")
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.delenv("MODAL_TOKEN_SECRET", raising=False)

    status, payload, _, _ = run(capsys, ["deploy", "--json"])

    assert status == cli.EXIT_FAILED and payload["error"]["code"] == "credentials_missing"
    assert "MODAL_TOKEN_ID" in payload["error"]["message"]


def test_deploy_hands_the_one_resolved_pair_to_the_subprocess_and_the_client(stub, monkeypatch, capsys):
    """M5: the deploy and the inspection that follows it target the same account, or neither runs."""
    runs: list = []
    used: list = []
    monkeypatch.setattr(cli, "run_deploy",
                        lambda command, environment: runs.append(environment) or 0)
    monkeypatch.setattr(cli, "_client", lambda modal, credentials=None: (
        used.append(credentials),
        modal.Client.from_credentials(*(credentials or cli._credentials())))[1])
    monkeypatch.setattr(cli, "deployed_seals", lambda app, environment, *, client=None: SEALS)

    status, _, _, _ = run(capsys, ["deploy", "--json"])

    assert status == 0
    assert (runs[0]["MODAL_TOKEN_ID"], runs[0]["MODAL_TOKEN_SECRET"]) == (TOKEN_ID, TOKEN_SECRET)
    assert used == [(TOKEN_ID, TOKEN_SECRET)]
    # Nothing about the pair is ever printed, in the envelope or in the human block.
    status, _, out, err = run(capsys, ["deploy"])
    assert status == 0 and TOKEN_ID not in out + err and TOKEN_SECRET not in out + err


def test_deploy_reads_the_deployed_images_own_seals_or_says_why_it_cannot(stub, monkeypatch, capsys):
    """M5: a deployment is pinned by what its image reports, never by a seal this host invented."""
    monkeypatch.setattr(cli, "run_deploy", lambda command, environment: 0)
    monkeypatch.setattr(cli, "deployed_seals", lambda app, environment, *, client=None: SEALS)
    status, payload, _, _ = run(capsys, ["deploy", "--json"])
    assert status == 0 and payload["seals"] == SEALS
    # The human block states the two seals too: a successful deploy that cannot name them is not one.
    status, _, out, _ = run(capsys, ["deploy"])
    assert status == 0 and SEALS["baked_manifest_sha256"] in out

    def unreadable(app, environment, *, client=None):
        raise modal.exception.NotFoundError("Lookup failed for Function")

    monkeypatch.setattr(cli, "deployed_seals", unreadable)
    status, payload, _, _ = run(capsys, ["deploy", "--json"])
    assert status == cli.EXIT_FAILED
    assert payload["error"]["code"] == "seals_unavailable"
    # The refusal is about *this* deployment, says what to do, and never claims a rollback: the
    # deploy happened, and the image it left behind is still there and running.
    message = payload["error"]["message"]
    assert cli.DEFAULT_APP in message and "main" in message and "im-approved" in message
    assert "deployed but unverified; do not pin" in message
    assert "NotFoundError" in message and "roll" not in message.lower()


@pytest.mark.parametrize("seals", [
    {"baked_manifest_sha256": None, "object_info_sha256": SEALS["object_info_sha256"]},
    {"baked_manifest_sha256": SEALS["baked_manifest_sha256"], "object_info_sha256": None},
    {"baked_manifest_sha256": None, "object_info_sha256": None},
])
def test_deploy_refuses_a_deployment_whose_own_report_states_no_seal(stub, monkeypatch, capsys, seals):
    """A receipt with a missing seal is not a receipt: no pin is filed from it."""
    monkeypatch.setattr(cli, "run_deploy", lambda command, environment: 0)
    monkeypatch.setattr(cli, "deployed_seals", lambda app, environment, *, client=None: dict(seals))

    status, payload, _, _ = run(capsys, ["deploy", "--json"])

    assert status == cli.EXIT_FAILED and payload["error"]["code"] == "seals_unavailable"
    assert "do not pin" in payload["error"]["message"]
    # No receipt is published at all — not a seals block full of ``None``, and not the autoscaler
    # read that follows it: nothing downstream of the seals runs for a deployment nobody may pin.
    assert "seals" not in payload and "autoscaler" not in payload


def test_deploy_spawns_calls_under_the_hosts_own_deadline_and_reports_a_call_that_never_answers(
        stub, monkeypatch):
    """#6726: a crash-looping deployment is reported in ``CHECK_DEADLINE_S``, not waited on.

    Both the preflight and the sync are spawned and then read back under the host's deadline, so a
    container that never answers — a broken ``protobuf`` import, say — ends in a refusal instead of
    a shell that waits as long as the provider keeps the call alive.
    """
    spawned: list = []

    class Call:
        def __init__(self, result):
            self.result = result

        def get(self, timeout=None):
            spawned.append(("get", timeout))
            if isinstance(self.result, BaseException):
                raise self.result
            return self.result

    class Function:
        def __init__(self, result):
            self.result = result

        def spawn(self, payload):
            spawned.append(("spawn", payload))
            return Call(self.result)

    assert cli.CHECK_DEADLINE_S == modal_worker.CHECK_DEADLINE_S == 600

    def sdk(result):
        return lambda: SimpleNamespace(Function=SimpleNamespace(
            from_name=lambda *args, **kwargs: Function(result)))

    monkeypatch.setattr(cli, "_client", lambda modal, credentials=None: "the-client")
    monkeypatch.setattr(cli, "_modal", sdk(json.dumps(dict(SEALS)).encode("utf-8")))
    assert cli.deployed_seals("astrid-cloud-tools", "main") == SEALS
    assert spawned == [("spawn", b"{}"), ("get", cli.CHECK_DEADLINE_S)]
    spawned.clear()

    # A call that runs out of time is a refusal naming the deployment, and it never suggests the
    # work stopped: the client stopped waiting, and nothing else.
    monkeypatch.setattr(cli, "_modal", sdk(TimeoutError("too slow")))
    with pytest.raises(cli.CliRefusal) as caught:
        cli.deployed_seals("astrid-cloud-tools", "main")
    assert caught.value.code == "check_timeout" and f"{cli.CHECK_DEADLINE_S:.0f}s" in str(caught.value)
    assert spawned == [("spawn", b"{}"), ("get", cli.CHECK_DEADLINE_S)]
    spawned.clear()

    # The SDK's own expiry is the same answer, and the sync's refusal says what is still true: the
    # container may be fetching and publishing right now, so its report — not the client — decides.
    monkeypatch.setattr(cli, "_modal", sdk(modal.exception.OutputExpiredError("the call expired")))
    with pytest.raises(cli.CliRefusal) as caught:
        cli.sync_models_remote("astrid-cloud-tools", "main", '{"name": "mozart-exp1"}')
    assert caught.value.code == "sync_timeout"
    assert "may still be fetching" in str(caught.value)
    assert spawned == [("spawn", '{"name": "mozart-exp1"}'), ("get", cli.CHECK_DEADLINE_S)]


def test_deploy_fails_closed_when_the_reading_call_itself_never_answers(stub, monkeypatch, capsys):
    """The whole path, not a seam: a preflight that never answers leaves a deployment nobody pins.

    Every other step runs for real against the recorded stand-in, so what fails here is exactly the
    one call that never comes back — not a stubbed-out deploy.
    """
    class Stalled:
        def get(self, timeout=None):
            assert timeout == cli.CHECK_DEADLINE_S
            raise TimeoutError("the container never answered")

    monkeypatch.setattr(cli, "run_deploy", lambda command, environment: 0)
    monkeypatch.setattr(modal.Function, "spawn", lambda self, *args, **kwargs: Stalled())

    status, payload, _, _ = run(capsys, ["deploy", "--json"])

    assert status == cli.EXIT_FAILED and payload["error"]["code"] == "seals_unavailable"
    message = payload["error"]["message"]
    assert "did not answer within" in message and "deployed but unverified; do not pin" in message
    assert cli.DEFAULT_APP in message and "im-approved" in message


def test_the_seals_are_read_back_through_the_deployed_cpu_preflight(monkeypatch):
    """M5: reading them is one ``check_job`` call with an empty payload — no GPU, no derivation."""
    asked: list = []
    payloads: list = []
    deadlines: list = []

    class Report:
        def spawn(self, payload):
            payloads.append(payload)
            return SimpleNamespace(
                get=lambda timeout=None: deadlines.append(timeout) or json.dumps(
                    {"schema": "astrid.cloud_tools.check/v1", **SEALS}).encode("utf-8"))

    monkeypatch.setattr(cli, "_modal", lambda: SimpleNamespace(
        Function=SimpleNamespace(from_name=lambda *args, **kwargs: asked.append((args, kwargs)) or Report())))

    assert cli.deployed_seals("astrid-cloud-tools", "main", client="the-client") == SEALS
    assert payloads == [b"{}"]  # an empty job: no graph is shipped and no GPU is requested
    # The call is spawned, then read back under the host's own deadline: never ``remote``'s wait.
    assert deadlines == [cli.CHECK_DEADLINE_S]
    assert asked == [(("astrid-cloud-tools", "check_job"),
                      {"environment_name": "main", "client": "the-client"})]
    # A report that is not JSON, or that omits a seal, is refused rather than filled in.
    monkeypatch.setattr(cli, "_modal", lambda: SimpleNamespace(Function=SimpleNamespace(
        from_name=lambda *args, **kwargs: SimpleNamespace(
            spawn=lambda payload: SimpleNamespace(get=lambda timeout=None: b"not json")))))
    with pytest.raises(cli.CliRefusal, match="not JSON"):
        cli.deployed_seals("astrid-cloud-tools", "main", client="the-client")


def test_status_reads_the_seals_back_only_when_asked(stub, monkeypatch, capsys):
    """``status`` stays one read of the deployment unless ``--seals`` asks for the receipt too."""
    asked: list = []
    monkeypatch.setattr(cli, "deployed_seals",
                        lambda app, environment, *, client=None: asked.append(app) or SEALS)

    status, payload, _, _ = run(capsys, ["status", "--json"])
    assert status == 0 and "seals" not in payload and asked == []

    status, payload, _, out = run(capsys, ["status", "--seals", "--json"])
    assert status == 0 and payload["seals"] == SEALS and asked == [cli.DEFAULT_APP]
    status, _, out, _ = run(capsys, ["status", "--seals"])
    assert status == 0 and f"seals: manifest {SEALS['baked_manifest_sha256']}" in out


def test_deploy_reports_a_failed_command_without_inspecting(stub, monkeypatch, capsys):
    monkeypatch.setattr(cli, "run_deploy", lambda command, environment: 2)

    status, payload, _, _ = run(capsys, ["deploy", "--json"])

    assert status == cli.EXIT_FAILED
    assert payload["error"]["code"] == "deploy_failed" and "exited 2" in payload["error"]["message"]
    assert stub.calls == []


def test_deploy_refuses_an_unknown_overlay_before_running_anything(refused_deploy, capsys):
    status, payload, _, _ = run(capsys, ["deploy", "--overlay", "no-such-overlay", "--json"])

    assert status == cli.EXIT_FAILED and payload["error"]["code"] == "invalid_overlay"
    assert refused_deploy == []


def test_deploy_reports_a_worker_the_deploy_did_not_leave_behind(stub, monkeypatch, capsys):
    monkeypatch.setattr(cli, "run_deploy", lambda command, environment: 0)
    stub.deployed = False

    status, payload, _, _ = run(capsys, ["deploy", "--json"])

    assert status == cli.EXIT_FAILED and payload["error"]["code"] == "not_deployed"


# -- sync-models -------------------------------------------------------------------------------------


@pytest.fixture
def refused_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(app, environment, overlay_json):
        raise AssertionError("sync_models_remote must not be called")

    monkeypatch.setattr(cli, "sync_models_remote", refuse)


def test_sync_models_dry_run_prints_the_declared_models(refused_sync, capsys):
    status, payload, _, _ = run(capsys, ["sync-models", "--overlay", "mozart-exp1", "--dry-run",
                                         "--json"])

    profile = load_overlay("mozart-exp1")
    assert status == 0
    assert payload["dry_run"] is True and payload["report"] is None
    assert payload["models"] == [{"dest": model["dest"], "repo_id": model["repo_id"],
                                  "filename": model["filename"], "sha256": model["sha256"]}
                                 for model in profile["models"]]
    assert payload["code_digest"] == overlay_code_digest(profile)
    assert payload["full_digest"] == overlay_full_digest(profile)


def test_sync_models_dry_run_human_lists_each_destination(refused_sync, capsys):
    status, _, out, _ = run(capsys, ["sync-models", "--overlay", "mozart-exp1", "--dry-run"])

    assert status == 0
    assert "sapiens2/sapiens2_1b_pose.safetensors" in out
    assert "dry run: nothing was fetched or verified" in out


def test_sync_models_returns_the_workers_own_report(monkeypatch, capsys):
    calls: list = []
    report = {"schema": "astrid.cloud_tools.sync/v1", "root": "/models",
              "models": [{"dest": "sapiens2/sapiens2_1b_pose.safetensors", "status": "kept",
                          "bytes": 4, "sha256": "a" * 64}]}

    def remote(app, environment, overlay_json):
        calls.append((app, environment, json.loads(overlay_json)))
        return json.dumps(report).encode("utf-8")

    monkeypatch.setattr(cli, "sync_models_remote", remote)

    status, payload, _, _ = run(capsys, ["sync-models", "--overlay", "mozart-exp1", "--json"])

    assert status == 0
    assert calls == [(cli.DEFAULT_APP, "main", load_overlay("mozart-exp1"))]
    assert payload["report"] == report and payload["dry_run"] is False


def test_sync_models_reports_a_report_that_is_not_json(monkeypatch, capsys):
    monkeypatch.setattr(cli, "sync_models_remote", lambda app, environment, overlay_json: b"nope")

    status, payload, _, _ = run(capsys, ["sync-models", "--overlay", "mozart-exp1", "--json"])

    assert status == cli.EXIT_FAILED and payload["error"]["code"] == "invalid_report"


def test_sync_models_requires_an_overlay(capsys):
    with pytest.raises(SystemExit) as caught:
        cli.main(["sync-models"])

    assert caught.value.code == cli.EXIT_USAGE
    assert "--overlay" in capsys.readouterr().err


def test_sync_models_refuses_an_unknown_overlay(refused_sync, capsys):
    status, payload, _, _ = run(capsys, ["sync-models", "--overlay", "no-such-overlay", "--json"])

    assert status == cli.EXIT_FAILED and payload["error"]["code"] == "invalid_overlay"


# -- the gateway route -------------------------------------------------------------------------------


def test_the_gateway_route_lists_every_command(capsys):
    from astrid.core.gateway import main as gateway_main

    assert gateway_main(["cloud_tools", "--help"]) == 0
    out = capsys.readouterr().out
    assert "astrid cloud_tools" in out
    for name in ("status", "pin", "emit-overlay", "deploy", "sync-models"):
        assert name in out
    assert "approve" not in out


def test_the_gateway_route_runs_a_command(plan_path, capsys):
    from astrid.core.gateway import main as gateway_main

    assert gateway_main(["cloud_tools", "emit-overlay", str(plan_path), "--name", "sam-exp1"]) == 0
    assert json.loads(capsys.readouterr().out) == overlay_from_requirements_plan(
        requirements_plan(), name="sam-exp1")


def test_the_gateway_route_propagates_a_refusal(capsys):
    from astrid.core.gateway import main as gateway_main

    assert gateway_main(["cloud_tools", "sync-models", "--overlay", "nope"]) == cli.EXIT_FAILED
    assert "invalid_overlay" in capsys.readouterr().err


def test_a_pack_without_a_cli_of_its_own_keeps_the_runtime_message(capsys):
    from astrid.core.gateway.dispatch import _dispatch_pack

    assert _dispatch_pack("vibecomfy", []) == 0
    assert "no declared CLI commands" in capsys.readouterr().out


def test_a_pack_module_that_is_not_a_cli_is_not_adopted():
    from astrid.core.gateway.dispatch import _pack_cli_main

    assert _pack_cli_main("h3_av") is None  # it exposes main() but no build_parser()
    assert _pack_cli_main("no_such_pack") is None
    assert _pack_cli_main("cloud_tools") is cli.main


def _machine_module():
    """The shipped ``machine.py``, loaded by path: the registry's protocol wrapper hides its seams."""
    path = Path(cli.__file__).resolve().parent / "extensions" / "generation.machine" / "machine.py"
    spec = importlib.util.spec_from_file_location("cloud_tools_machine_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# -- the one provider binding ------------------------------------------------------------------------


def test_the_provider_account_ref_is_the_documented_digest():
    assert transport.provider_account_ref(TOKEN_ID) == hashlib.sha256(
        b"modal\x00" + TOKEN_ID.encode("utf-8")).hexdigest()
    assert transport.provider_account_ref(f"  {TOKEN_ID}  ") == transport.provider_account_ref(TOKEN_ID)


def test_the_machine_binding_reuses_the_one_provider_account_ref():
    credentials = {"MODAL_TOKEN_ID": TOKEN_ID, "MODAL_TOKEN_SECRET": TOKEN_SECRET}
    owner = _machine_module()._Owner(credentials.__getitem__)

    assert owner.provider_account_ref == transport.provider_account_ref(TOKEN_ID)
    assert TOKEN_SECRET not in owner.provider_account_ref


def test_the_shipped_pin_still_names_no_deployed_image():
    deployment = _machine_module().DEPLOYMENT
    assert deployment["app"] == cli.DEFAULT_APP and deployment["environment"] == "main"
    assert deployment["image_id"] is None


# -- the pack must import and parse without the pinned SDK (minkhole R18, F2) ------------------------


NO_SDK_SCRIPT = r'''
import contextlib
import importlib.abc
import io
import json
import sys


class _BlockModal(importlib.abc.MetaPathFinder):
    """Make ``import modal`` fail, exactly as a machine without the ``dev`` extra would."""

    def find_spec(self, name, path=None, target=None):
        if name == "modal" or name.startswith("modal."):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return None


sys.meta_path.insert(0, _BlockModal())

from astrid.packs.cloud_tools import cli  # noqa: E402
from astrid.packs.cloud_tools import transport  # noqa: E402

sink = io.StringIO()
with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
    try:
        cli.main(["--help"])
        help_code = None
    except SystemExit as exc:
        help_code = exc.code
    status_code = cli.main(["status", "--json"])
    transcript = sink.getvalue()

envelope = json.loads([line for line in transcript.splitlines() if line.startswith("{")][-1])
print(json.dumps({"help_code": help_code, "status_code": status_code,
                  "status_error": envelope["error"]["code"],
                  "status_message": envelope["error"]["message"],
                  "status_pricing": envelope["pricing"],
                  "install_hint": transport.install_hint(),
                  "modal_imported": "modal" in sys.modules}))
'''


def test_the_cli_parses_and_refuses_in_words_without_the_pinned_modal_sdk():
    """F2: with no ``modal`` importable, ``--help`` exits 0 and ``status`` reaches the refusal."""
    completed = subprocess.run([sys.executable, "-c", NO_SDK_SCRIPT],
                               capture_output=True, text=True, timeout=120)
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)

    assert result["help_code"] == 0
    assert result["status_code"] == cli.EXIT_FAILED
    assert result["status_error"] == "sdk_unavailable"
    assert result["modal_imported"] is False
    # M1: the refusal names the one install line, and the offline answer still carries the pin the
    # cold-start path asks about first.
    assert result["status_message"] == f"the Modal SDK is not installed; run {result['install_hint']}"
    assert result["install_hint"] == transport.install_hint()
    assert result["status_pricing"] == {"priced": False, "conservative_ceiling_usd_micros": None,
                                        "conservative_ceiling_usd": None, "max_run_seconds": 600}


def test_the_sdk_free_fallback_table_mirrors_the_worker_module():
    """The literals the CLI falls back to without the SDK must equal what ``modal_worker`` declares."""
    from astrid.packs.cloud_tools import modal_worker

    assert {name: getattr(modal_worker, name) for name in cli.WORKER_FALLBACK} == cli.WORKER_FALLBACK


# -- the CLI and the machine resolve the same credential source (minkhole R18, F11/B8) ---------------


def test_credentials_resolve_from_the_shared_astrid_env_file(monkeypatch, tmp_path):
    """F11: the CLI honours ``astrid.env`` exactly as the machine transport does, and echoes nothing."""
    env_file = tmp_path / "astrid.env"
    env_file.write_text("MODAL_TOKEN_ID=file-id\nMODAL_TOKEN_SECRET=file-secret\n", encoding="utf-8")
    monkeypatch.setenv("ASTRID_ENV_FILE", str(env_file))
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.delenv("MODAL_TOKEN_SECRET", raising=False)

    assert cli._credentials() == ("file-id", "file-secret")

    binding = cli._provider_binding()
    assert binding["token_id"] == "present" and binding["token_secret"] == "present"
    assert "file-secret" not in json.dumps(binding) and "file-id" not in json.dumps(binding)


def test_credentials_fall_back_to_the_process_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRID_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.setenv("MODAL_TOKEN_ID", TOKEN_ID)
    monkeypatch.setenv("MODAL_TOKEN_SECRET", TOKEN_SECRET)

    assert cli._credentials() == (TOKEN_ID, TOKEN_SECRET)


def test_credentials_refuse_in_words_when_neither_source_has_the_pair(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRID_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.setenv(transport.MODAL_CONFIG_ENV, str(tmp_path / "absent-modal.toml"))
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.delenv("MODAL_TOKEN_SECRET", raising=False)

    with pytest.raises(cli.CliRefusal) as caught:
        cli._credentials()

    assert caught.value.code == "credentials_missing"
    assert "shared astrid.env" in str(caught.value)
    assert "MODAL_TOKEN_ID" in str(caught.value) and "MODAL_TOKEN_SECRET" in str(caught.value)


@pytest.mark.parametrize("half", ["MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"])
def test_a_lone_half_of_the_pair_is_refused_rather_than_completed_from_another_source(monkeypatch,
                                                                                      tmp_path, half):
    """M5: half a pair from here and none from there targets an account nobody configured."""
    env_file = tmp_path / "astrid.env"
    env_file.write_text(f"{half}=a-lone-half\n", encoding="utf-8")
    monkeypatch.setenv("ASTRID_ENV_FILE", str(env_file))
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.delenv("MODAL_TOKEN_SECRET", raising=False)
    monkeypatch.setenv(transport.MODAL_CONFIG_ENV, str(tmp_path / "absent-modal.toml"))

    with pytest.raises(cli.CliRefusal) as caught:
        cli._credentials()

    other = "MODAL_TOKEN_SECRET" if half == "MODAL_TOKEN_ID" else "MODAL_TOKEN_ID"
    assert caught.value.code == "credentials_partial"
    assert half in str(caught.value) and other in str(caught.value)
    assert "a-lone-half" not in str(caught.value)

    # Naming the other half in the environment does not complete it: that is a mixture of two
    # sources, and half a pair from here and half from there names an account neither source has.
    monkeypatch.setenv(other, "the-other-half")
    with pytest.raises(cli.CliRefusal) as caught:
        cli._credentials()
    assert caught.value.code == "credentials_partial"
    assert "different sources" in str(caught.value)
    assert "the-other-half" not in str(caught.value)

    # One source holding both halves is the only thing that resolves, in either order.
    env_file.write_text(f"{half}=a-lone-half\n{other}=the-other-half\n", encoding="utf-8")
    monkeypatch.delenv(other, raising=False)
    assert cli._credentials() == (("a-lone-half", "the-other-half") if half == "MODAL_TOKEN_ID"
                                  else ("the-other-half", "a-lone-half"))


@pytest.mark.parametrize("first,second", [("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"),
                                          ("MODAL_TOKEN_SECRET", "MODAL_TOKEN_ID")])
def test_the_two_halves_of_the_pair_are_never_taken_from_different_sources(monkeypatch, tmp_path,
                                                                          first, second):
    """M5: one half in the shared file and the other in the environment is refused, not completed."""
    env_file = tmp_path / "astrid.env"
    env_file.write_text(f"{first}=from-the-shared-file\n", encoding="utf-8")
    config = tmp_path / "modal.toml"
    config.write_text('[peteromallet]\ntoken_id = "profile-id"\ntoken_secret = "profile-secret"\n'
                      'active = true\n', encoding="utf-8")
    monkeypatch.setenv("ASTRID_ENV_FILE", str(env_file))
    monkeypatch.setenv(transport.MODAL_CONFIG_ENV, str(config))
    monkeypatch.setenv(transport.MODAL_PROFILE_ENV, "peteromallet")
    monkeypatch.setenv(second, "from-the-environment")

    with pytest.raises(cli.CliRefusal) as caught:
        cli._credentials()

    assert caught.value.code == "credentials_partial"
    assert "different sources" in str(caught.value)
    assert first in str(caught.value) and second in str(caught.value)
    assert "shared astrid.env" in str(caught.value) and "environment" in str(caught.value)
    for value in ("from-the-shared-file", "from-the-environment", "profile-secret"):
        assert value not in str(caught.value)
    # Neither a profile nor any other source completes the pair: only one source holding both does.
    assert cli._provider_binding() == {"token_id": "missing", "token_secret": "missing",
                                       "provider_account_ref": None}


@pytest.mark.parametrize("half", ["MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"])
def test_a_half_in_the_environment_is_never_completed_from_a_modal_profile(monkeypatch, tmp_path,
                                                                          half):
    """M5: a complete profile never fills in half a pair that a higher-precedence source started."""
    config = tmp_path / "modal.toml"
    config.write_text('[peteromallet]\ntoken_id = "profile-id"\ntoken_secret = "profile-secret"\n'
                      'active = true\n', encoding="utf-8")
    monkeypatch.setenv("ASTRID_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.setenv(transport.MODAL_CONFIG_ENV, str(config))
    monkeypatch.setenv(transport.MODAL_PROFILE_ENV, "peteromallet")
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.delenv("MODAL_TOKEN_SECRET", raising=False)
    monkeypatch.setenv(half, "from-the-environment")

    with pytest.raises(cli.CliRefusal) as caught:
        cli._credentials()

    other = "MODAL_TOKEN_SECRET" if half == "MODAL_TOKEN_ID" else "MODAL_TOKEN_ID"
    assert caught.value.code == "credentials_partial"
    assert f"only {half} in the environment is set" in str(caught.value)
    assert f"{other} is set nowhere" in str(caught.value)
    assert "from-the-environment" not in str(caught.value)
    # The profile is still the machine's own when no shared source names any half of the pair.
    monkeypatch.delenv(half, raising=False)
    assert cli._credentials() == ("profile-id", "profile-secret")


def test_a_complete_modal_profile_supplies_the_pair_when_no_shared_source_does(monkeypatch, tmp_path):
    """M5: a machine whose tokens live only in ``.modal.toml`` can still deploy and inspect."""
    config = tmp_path / "modal.toml"
    config.write_text('[peteromallet]\ntoken_id = "profile-id"\ntoken_secret = "profile-secret"\n'
                      'active = true\n', encoding="utf-8")
    monkeypatch.setenv("ASTRID_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.setenv(transport.MODAL_CONFIG_ENV, str(config))
    monkeypatch.setenv(transport.MODAL_PROFILE_ENV, "peteromallet")
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.delenv("MODAL_TOKEN_SECRET", raising=False)

    assert cli._credentials() == ("profile-id", "profile-secret")
    assert transport.profile_name() == "peteromallet"
    binding = cli._provider_binding()
    assert binding["token_id"] == "present" and binding["token_secret"] == "present"
    assert "profile-secret" not in json.dumps(binding)

    # A profile that names only one half is refused, and a profile name that is not there is too.
    config.write_text('[peteromallet]\ntoken_id = "profile-id"\nactive = true\n', encoding="utf-8")
    with pytest.raises(cli.CliRefusal) as caught:
        cli._credentials()
    assert caught.value.code == "credentials_config" and "complete token pair" in str(caught.value)

    monkeypatch.setenv(transport.MODAL_PROFILE_ENV, "no-such-profile")
    with pytest.raises(cli.CliRefusal) as caught:
        cli._credentials()
    assert caught.value.code == "credentials_config" and "no-such-profile" in str(caught.value)


def test_the_one_install_line_names_the_requirement_the_dev_extra_pins():
    """M1: the hint an operator is given, and the pin ``pyproject.toml`` installs, cannot drift."""
    assert transport.MODAL_REQUIREMENT == "modal[api-proxy-support]==1.7.0"
    assert transport.install_hint() == (f"pip install '{transport.MODAL_REQUIREMENT}'"
                                       f" (see {transport.SKILL})")
    pyproject = (PACK.parents[2] / "pyproject.toml").read_text(encoding="utf-8")
    dev = pyproject.split("[project.optional-dependencies]", 1)[1]
    assert f'"{transport.MODAL_REQUIREMENT}"' in dev.split("]", 1)[1]

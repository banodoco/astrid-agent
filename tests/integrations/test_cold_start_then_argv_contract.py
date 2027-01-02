"""Plan 146 DP-4. Exercise emitted recovery commands without a deployment or an engine."""

from __future__ import annotations

import importlib.util
import json
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from astrid.core.generation import cli, settings
from astrid.packs.cloud_tools import cli as cloud
from astrid.packs.cloud_tools import deployment_registry
from astrid.sdk import storage_root
from tests.core.generation.test_spend_bearing_api_refusal import _refuse, _workflow
from vibecomfy.node_packs import SPEND_BEARING_API_CLASSES


def forget_profile_bound_machine_modules() -> None:
    """Drop every machine module the registry cached, so the next case imports its own.

    ``ExtensionRegistry.entry`` keeps one module per verified driver in ``sys.modules`` for
    the whole process, and that module snapshots the deployment profile it was imported
    under. A module imported while this file selected a profile refuses every later test in
    the process ("the deployment changed since this machine loaded"), so the eviction cannot
    be registered with ``monkeypatch``: its teardown would put the evicted module back.
    """
    for name, module in list(sys.modules.items()):
        if (name.startswith("_astrid_machine_")
                and getattr(module, "__file__", None) == str(cloud.MACHINE)):
            del sys.modules[name]


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("A preview attempted live transport, an engine launch or a child process")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path / "data"))
    monkeypatch.delenv(deployment_registry.PROFILE_ENV, raising=False)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(cli, "_open_client", forbidden)
    monkeypatch.setattr(cloud, "_modal", forbidden)
    monkeypatch.setattr(settings, "placement_default", lambda *args, **kwargs: {})

    # A previous case may have selected a profile or loaded different packs.
    # Retain all on-disk provenance checks while isolating the two caches.
    from vibecomfy.porting.object_info import consume
    # Separate CLI invocations do not share an imported machine singleton.
    # Isolate this one verified file module across test profiles, retaining
    # the real registry admission, digest and source checks in each case.
    forget_profile_bound_machine_modules()
    cloud._machine.cache_clear()
    consume.reset_cache()
    yield
    consume.reset_cache()
    cloud._machine.cache_clear()
    forget_profile_bound_machine_modules()


def test_partner_node_refuses_even_when_the_operator_offered_code_consent():
    partner = sorted(SPEND_BEARING_API_CLASSES)[0]
    retry = ["astrid", "generate", "workflow", "workflow.py", "--placement", "modal",
             "--json", "--consent", "code"]
    refusal = _refuse(_workflow(partner), placement_class="modal", retry_argv=retry).to_envelope()
    assert refusal["issues"][0]["code"] == "spend_bearing_api_class"
    assert refusal["issues"][0]["details"]["class_types"] == [partner]
    fix = refusal["fixes"][0]
    assert fix["who"] == "human"
    then = fix["instruction"]["then_argv"]
    assert then[:3] == ["astrid", "generate", "workflow"]
    assert "--consent" not in then and then.count("--dry-run") == 1
    assert cli._parser(include_requirements=True).parse_args(then[2:]).dry_run


def test_sealed_import_failure_rechecks_the_deployment_without_installing(monkeypatch, capsys):
    # Load the real worker's pure refusal code without binding any provider SDK.
    fake = MagicMock()
    fake.is_local.return_value = False
    monkeypatch.setitem(sys.modules, "modal", fake)
    spec = importlib.util.spec_from_file_location(
        "_offline_worker", Path(cloud.__file__).with_name("modal_worker.py"))
    worker = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, worker)
    spec.loader.exec_module(worker)

    graph = {"1": {"class_type": "NopeLoader", "inputs": {}}}
    refusal, = worker.import_refusals(graph, {})
    assert refusal["reason"] == "cpu_import_failed"
    assert refusal["node"] == "NopeLoader"
    assert refusal["pack"] == worker.APP_NAME
    assert refusal["error_class"] == "ImportError"
    fix, = refusal["fixes"]
    assert fix["kind"] == "human"
    then = fix["then_argv"]
    assert then == ["astrid", "cloud_tools", "status", "--json"]

    _fake_status(monkeypatch)
    assert cloud.main(then[2:]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["command"] == "status" and status["image_id"] == "im-fixture"
    assert status["pin"]["pinned"] is False


def _fake_status(monkeypatch):
    monkeypatch.setattr(cloud, "_modal", lambda: object())
    monkeypatch.setattr(cloud, "_client", lambda provider: object())
    monkeypatch.setattr(cloud, "_function_report", lambda *args: {
        "image_id": "im-fixture", "gpus": ["L40S"], "cpu": 2, "memory_mib": 2048, "timeout": 600})
    monkeypatch.setattr(cloud, "_autoscaler_report", lambda *args: {})
    monkeypatch.setattr(cloud, "_volume_report", lambda *args: {"listed": False, "name": "fixture"})
    monkeypatch.setattr(cloud, "_provider_binding", lambda: {"token_id": False, "token_secret": False})


def _two_packs(tmp_path):
    source = tmp_path / "two packs.json"
    graph = {
        "1": {"class_type": "EmptyImage", "inputs": {
            "width": 64, "height": 64, "batch_size": 1, "color": 0}},
        "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0], "filename_prefix": "out"}},
        "7": {"class_type": "H3MotionContext", "inputs": {}},
        "8": {"class_type": "SAMAudioPipelineLoader", "inputs": {}},
    }
    source.write_text(json.dumps(graph), encoding="utf-8")
    return source


def _invoke(argv, expected_rc, capsys):
    assert argv[:2] in (["astrid", "generate"], ["astrid", "cloud_tools"])
    assert argv[2] in ("import", "requirements", "workflow", "status")
    assert "--json" in argv and not any(
        flag.split("=")[0] in {"--execute", "--approval-ref", "--apply"} for flag in argv)
    if argv[2] == "workflow":
        assert argv.count("--dry-run") == 1
    command = cli if argv[1] == "generate" else cloud
    result = command.main(argv[2:])
    payload = json.loads(capsys.readouterr().out)
    assert result == expected_rc, payload
    return payload


def _operator_profile(tmp_path, monkeypatch):
    """The operator selected this fake build before the test. No pin is inferred from a refusal."""
    identity = deployment_registry.build_identity(
        base_engine_revision="6bfaacc67c2103481e5f0c84d75257cd0581d86a",
        recipe="linux-x86_64-cu130", overlay_code_digest="sha256:" + "a" * 64, gpu="L40S")
    build = {
        "build_identity": identity, "image_id": "im-fixture",
        "baked_manifest_sha256": "sha256:" + "b" * 64, "object_info_sha256": "sha256:" + "c" * 64,
        "price_card": {"usd_micros_per_second": 1, "setup_usd_micros": 0,
                       "storage_usd_micros": 0, "transfer_usd_micros": 0},
        "approved_at": "2026-12-26T00:00:00Z", "source": "astrid cloud_tools pin --profile h3",
    }
    directory = deployment_registry.registry_directory(tmp_path / "data")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "h3.json").write_text(json.dumps({
        "schema": deployment_registry.SCHEMA, "profile": "h3", "app": "astrid-cloud-tools",
        "environment": "main", "function": "run_job", "cache_volume": "astrid-r18-h3av-weights",
        "max_run_seconds": 600, "deployments": {deployment_registry.identity_key(identity): build},
    }), encoding="utf-8")
    monkeypatch.setenv(deployment_registry.PROFILE_ENV, "h3")


@pytest.mark.parametrize("configured", [False, True], ids=["unpriced", "operator-profile"])
def test_imported_two_pack_preview_follows_issued_rechecks_to_operator_pin(
        tmp_path, monkeypatch, capsys, configured):
    """The two exact sources are fixture inputs. No operator decisions are invented mid-replay."""
    from tests.core.generation.test_generate_inspect_import import COMMIT
    from tests.core.generation.test_requirements_preview import SAM_COMMIT, SAM_REPO

    if configured:
        _operator_profile(tmp_path, monkeypatch)
    else:
        _fake_status(monkeypatch)
    first = ["astrid", "generate", "import", str(_two_packs(tmp_path)), "--json",
             "--add", f"https://github.com/example/ComfyUI-H3-Motion-MultiRef@{COMMIT}:H3MotionContext",
             "--add", f"{SAM_REPO}@{SAM_COMMIT}:SAMAudioPipelineLoader"]
    imported = _invoke(first, 0, capsys)
    assert {pin["commit"] for pin in imported["pins_recorded"]} == {COMMIT, SAM_COMMIT}
    preview = _invoke(imported["then_argv"], 2, capsys)
    assert preview["issues"][0]["code"] == "needs_consent"
    consent, = preview["fixes"]
    assert consent["id"] == "approve-node-code" and consent["who"] == "human"
    then = consent["instruction"]["then_argv"]
    # Only the two pre-reviewed code recipes in this fixture may be replayed.
    # An unexpected class, source, recipe or placement requires a new decision.
    reviewed = {"3280cd347e1eb41dfa9be38a33487603200c673a72a56b00689d8fcee6505ff4",
                "1b8fd5ccc0aaed810af45cf0559e0d220047a1ee5a8929398d70b12962ead70f"}
    approvals = preview["issues"][0]["details"]["approvals"]
    assert {item["approval_sha256"] for item in approvals} == reviewed
    assert then.count("--consent") == 2
    assert {then[i + 1] for i, flag in enumerate(then) if flag == "--consent"} == {
        "code=" + digest[:12] for digest in reviewed}
    # In a disposable, offline dry run only. Never submit or persist an approval.
    quote = _invoke(then, 0 if configured else 2, capsys)
    if configured:
        _assert_priced_stop(quote, capsys, tmp_path, monkeypatch)
        return
    assert quote["issues"][0]["code"] == "input_rejected"
    fix, = quote["fixes"]
    assert fix["details"]["who"] == "human"
    assert "astrid cloud_tools pin --profile" in fix["details"]["action"]
    status = _invoke(fix["details"]["then_argv"], 0, capsys)
    assert status["command"] == "status" and status["pin"]["pinned"] is False


def test_unpinned_import_reconciles_the_original_json_before_operator_selection(tmp_path, monkeypatch, capsys):
    import vibecomfy
    from tests.core.generation.test_requirements_preview import SAM_COMMIT, SAM_REPO
    from tests.core.generation.test_requirements_reconcile import RecordingRegistry
    from vibecomfy.registry import pack_resolver
    from vibecomfy.requirements import _sources

    # Replay only the recorded Git tree and registry transport. The planner and
    # resolver themselves must inspect the real graph and own all recommendations.
    def inspect_source(repo, commit, **kwargs):
        assert (repo, commit) == (SAM_REPO, SAM_COMMIT)
        files = Path(vibecomfy.__file__).resolve().parents[1] / "tests" / "fixtures" / "requirements"
        return json.loads((files / "sam.source-inspection.json").read_text(encoding="utf-8"))

    transport = RecordingRegistry(pack_resolver)
    resolve = pack_resolver.resolve_missing_nodes

    def offline_resolve(records, **kwargs):
        return resolve(records, registry_client=transport, manager_client=transport,
                       github_client=transport, **kwargs)

    monkeypatch.setattr(_sources, "inspect_source", inspect_source)
    monkeypatch.setattr(pack_resolver, "resolve_missing_nodes", offline_resolve)
    source = _two_packs(tmp_path)
    imported = _invoke(["astrid", "generate", "import", str(source), "--json"], 0, capsys)
    assert imported["missing_classes"] == ["H3MotionContext"]
    fix, = imported["fixes"]
    assert fix["scope"] == "read_only"
    # A setup-contract fix carries its command in instruction.then_argv.
    then = fix["instruction"]["then_argv"]
    assert then[:3] == ["astrid", "generate", "requirements"]
    assert Path(then[3]).read_bytes() == source.read_bytes()
    plan = _invoke(then, 2, capsys)
    assert plan["target"]["placement_class"] == "modal"
    assert "plan" in plan
    assert any(gap["code"] == "node_class_unresolved" for gap in plan["plan"]["gaps"])
    assert any(fix["who"] == "human" and fix["details"].get("selection_required")
               for fix in plan["fixes"])


def _assert_priced_stop(quote, capsys, tmp_path, monkeypatch):
    from dataclasses import replace
    from astrid.core.generation.placement import PaidCallAboveApproval, PaidCallApproval, PaidCallUnpriced

    assert quote["status"] == "ready"
    target = quote["target"]
    assert target["paid"] is True and target["state"] == "pending_host_readiness"
    assert len(target["provider_binding"]) == len(target["request_sha256"]) == 64
    fix, = quote["fixes"]
    assert (fix["id"], fix["scope"], fix["who"]) == ("review-modal-price", "read_only", "human")
    then = fix["instruction"]["then_argv"]
    quoted = fix["details"]["pin"]
    assert then == ["astrid", "cloud_tools", "status", "--profile", "h3",
                    "--quote-pin", quoted["quote_pin"], "--json"]
    # The status check selects its profile from the environment, so the fix emits
    # the export the command needs beside the command itself.
    assert fix["details"]["export"] == {deployment_registry.PROFILE_ENV: "h3"}
    assert f"{deployment_registry.PROFILE_ENV}=h3" in fix["instruction"]["step"]
    report = _invoke(then, 0, capsys)
    pin = report["pin"]
    assert report["local_only"] and pin == quoted
    # Applying only the emitted export is enough for the emitted command to run.
    monkeypatch.delenv(deployment_registry.PROFILE_ENV, raising=False)
    for name, value in fix["details"]["export"].items():
        monkeypatch.setenv(name, value)
    assert _invoke(then, 0, capsys)["pin"] == quoted
    assert pin["pinned"] and pin["profile"] == "h3" and pin["image_id"] == "im-fixture"
    surface = pin["surface"]
    assert surface["pinned_usd_micros"] == 600
    assert surface["reference_usd_micros"] > surface["pinned_usd_micros"]
    limit = surface["effective_usd_micros"]
    assert limit == surface["reference_usd_micros"] and surface["diverges"] is True

    # An inert, expired in-memory value tests only price enforcement. Do not
    # issue, store, read or submit a host approval or contact a service.
    approval = PaidCallApproval(
        account_id="fixture", project_id="fixture", provider_binding=target["provider_binding"],
        request_sha256=target["request_sha256"], expires_at=1, max_usd_micros=limit,
        compute_usd_micros=0, setup_usd_micros=0, storage_usd_micros=0, transfer_usd_micros=0)
    args = dict(profile=pin["profile"], gpu=pin["gpu"], source=pin["source"],
                pinned_price_card=pin["price_card"], reference=pin["reference"],
                max_run_seconds=target["max_lifetime_s"])
    assert approval.price_surface(**args) == surface
    with pytest.raises(PaidCallAboveApproval):
        replace(approval, max_usd_micros=limit - 1).price_surface(**args)
    with pytest.raises(PaidCallUnpriced):
        approval.price_surface(**{**args, "reference": None})

    # An environment change must not substitute a different valid profile.
    directory = deployment_registry.registry_directory(tmp_path / "data")
    document = json.loads((directory / "h3.json").read_text(encoding="utf-8"))
    (directory / "alternate.json").write_text(json.dumps({**document, "profile": "alternate"}))
    monkeypatch.setenv(deployment_registry.PROFILE_ENV, "alternate")
    assert _invoke(then, cloud.EXIT_FAILED, capsys)["error"]["code"] == "quote_pin_changed"
    monkeypatch.setenv(deployment_registry.PROFILE_ENV, "h3")
    from astrid.packs.cloud_tools import reference_pricing
    with monkeypatch.context() as prices:
        old = reference_pricing.PRICE_CARDS["L40S"]
        prices.setitem(reference_pricing.PRICE_CARDS, "L40S",
                       {**old, "setup_usd_micros": old["setup_usd_micros"] + 1})
        assert _invoke(then, cloud.EXIT_FAILED, capsys)["error"]["code"] == "quote_pin_changed"
    assert _invoke(then, 0, capsys)["pin"] == quoted
    # The same profile and visible image ID must not hide a changed seal.
    build, = document["deployments"].values()
    build["object_info_sha256"] = "sha256:" + "d" * 64
    (directory / "h3.json").write_text(json.dumps(document))
    assert _invoke(then, cloud.EXIT_FAILED, capsys)["error"]["code"] == "quote_pin_changed"


def test_cached_validator_cannot_reuse_a_replaced_pin(tmp_path, monkeypatch):
    _operator_profile(tmp_path, monkeypatch)
    machine = cloud._machine()
    policy = {"kind": "modal", "engine": "comfyui"}
    machine.validate_policy(policy)
    directory = deployment_registry.registry_directory(tmp_path / "data")
    document = json.loads((directory / "h3.json").read_text(encoding="utf-8"))
    (directory / "alternate.json").write_text(json.dumps({**document, "profile": "alternate"}))
    monkeypatch.setenv(deployment_registry.PROFILE_ENV, "alternate")
    with pytest.raises(machine.ModalRefusal, match="deployment changed"):
        machine.validate_policy(policy)
    monkeypatch.setenv(deployment_registry.PROFILE_ENV, "h3")
    machine.validate_policy(policy)
    build, = document["deployments"].values()
    build["object_info_sha256"] = "sha256:" + "d" * 64
    (directory / "h3.json").write_text(json.dumps(document))
    with pytest.raises(machine.ModalRefusal, match="deployment changed"):
        machine.validate_policy(policy)

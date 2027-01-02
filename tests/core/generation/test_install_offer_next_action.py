"""94-F: the unavailable install offer and the manual setup route."""
import copy
import json
import sys
from types import SimpleNamespace

import pytest

from astrid.core import engine_cli
from astrid.core.generation import cli, comfy_portable, gpu_environment, preflight
from astrid.sdk.generation import GenerationFacade
from tests.core.generation.environment_states import fake_disk_usage, fake_gpu, snapshot
from tests.core.generation.test_comfy_portable_install import case  # noqa: F401
from tests.core.generation.test_desktop_rungs import installation_for
from tests.core.generation.test_generate_targets_desktop import OTHER, URL, scenario


UNAVAILABLE = "Astrid has no managed ComfyUI install for this route."
MANUAL = "manually install and start your own ComfyUI"
RECHECK = ["astrid", "generate", "targets", "--placement", "auto"]


def _snapshot(path, store):
    return snapshot(path), copy.deepcopy(store.documents), copy.deepcopy(store.receipts)


def _assert_no_release_claim(action):
    """A6/C10: the refusal states the limitation, never the release number."""
    assert "Release" not in action["step"]
    alternative = action.get("alternative")
    if alternative is not None:
        assert "Release" not in alternative["step"]


@pytest.fixture
def no_managed_install(monkeypatch, scenario):
    """Any attempt to qualify or construct an install via E/C/D is a bug."""
    def unexpected(*args, **kwargs):
        pytest.fail("Release 16 offer must not probe compute or an installer")

    monkeypatch.setattr(preflight, "_managed_install_fix", unexpected)
    monkeypatch.setattr(gpu_environment, "detect_nvidia", unexpected)
    monkeypatch.setattr(gpu_environment, "probe_compute", unexpected)
    monkeypatch.setattr(comfy_portable, "load_pin", unexpected)
    monkeypatch.setattr(comfy_portable, "build_offer", unexpected)
    monkeypatch.setattr(engine_cli, "_managed_preview", unexpected, raising=False)
    return scenario


@pytest.fixture
def empty_linux(monkeypatch, no_managed_install):
    state, _ = no_managed_install
    state["installations"] = []
    state["servers"] = []
    monkeypatch.setattr(preflight, "_platform", lambda: "linux")
    return state


@pytest.mark.parametrize("through", ["compatible", "computes"])
def test_linux_no_target_names_unavailable_and_manual_setup(
    empty_linux, through, tmp_path, generation_settings_store, capsys,
):
    before = _snapshot(tmp_path, generation_settings_store)
    facade = GenerationFacade()
    kwargs = {} if through == "compatible" else {
        "through": "computes", "compute_device": "cuda:0",
        "required_operations": ["matmul_fp32"],
    }
    payload = facade.targets(**kwargs)
    _assert_no_release_claim(payload["next_action"])
    assert payload["status"] == "blocked"
    assert payload["ladder"]["through"] == through
    assert payload["ladder"]["stopped_at"] == "installed"
    assert payload["ladder"]["rungs"][0]["reason"] == "no_install_found"
    assert all(row["state"] == "unchecked" and row["reason"] == "not_reached"
               for row in payload["ladder"]["rungs"][1:])
    assert payload["issues"][0]["details"]["reason"] == "no_install_found"
    action = payload["next_action"]
    assert action["who"] == "person"
    assert action["argv"] is None and action["choices"] is None
    assert action["then_argv"] == RECHECK
    assert "requires_consent" not in action
    assert UNAVAILABLE in action["step"] and MANUAL in action["step"]
    assert "CPU mode" in action["step"]
    assert "Release" not in action["step"]
    alternative = action["alternative"]
    assert set(alternative) == {"kind", "owner", "available", "step"}
    assert alternative["kind"] == "separate_copy"
    assert alternative["owner"] == "plan-94" and alternative["available"] is False
    assert UNAVAILABLE in alternative["step"] and MANUAL in alternative["step"]
    assert len(payload["issues"]) == len(payload["fixes"]) == 1
    assert payload["fixes"][0]["scope"] == "attached_target"
    assert payload["fixes"][0]["details"]["guidance"] == action["step"]
    assert payload["fixes"][0]["details"]["then_argv"] == RECHECK
    argv = ["targets", "--json"]
    if through == "computes":
        argv += ["--through", through, "--compute-device", "cuda:0",
                 "--required-operation", "matmul_fp32"]
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out) == payload
    assert facade.targets(**kwargs) == payload
    assert _snapshot(tmp_path, generation_settings_store) == before


def test_manual_setup_recheck_preserves_attachment_consent(
    empty_linux, monkeypatch, tmp_path, generation_settings_store,
):
    facade = GenerationFacade()
    before = _snapshot(tmp_path, generation_settings_store)
    first = facade.targets()
    assert first["next_action"]["then_argv"] == RECHECK

    # The person started their own server; discovery may propose it but
    # cannot attach it, download models or authorize compute automatically.
    empty_linux["servers"] = [{"url": URL}]
    def probe(url, path):
        assert url == URL
        if path == "/system_stats":
            return {"system": {"comfyui_version": "0.8"}, "devices": []}
        assert path == "/object_info"
        return {"ExampleNode": {}}

    monkeypatch.setattr(preflight, "_comfy_get_json", probe)
    checked = facade.targets(placement=RECHECK[-1])
    assert checked["status"] == "ready"
    assert checked["target"]["endpoint"] == URL
    action = checked["next_action"]
    assert action["alternative"] is None
    assert action["requires_consent"] == "attach_existing"
    assert action["argv"] == ["astrid", "generate", "settings", "set", "placement", URL]
    # Decline by not executing the writer. There is no alternative install.
    assert facade.targets() == checked
    explicit = facade.targets(placement=URL)
    assert explicit["status"] == "ready" and explicit["next_action"] is None
    assert _snapshot(tmp_path, generation_settings_store) == before


@pytest.mark.parametrize("failure,reason", [
    (TimeoutError, "timeout"),
    (PermissionError, "access_denied"),
    (OSError, "discovery_incomplete"),
])
def test_incomplete_discovery_never_becomes_install_offer(
    empty_linux, monkeypatch, failure, reason, tmp_path, generation_settings_store,
):
    def failed(*args):
        raise failure("probe")

    monkeypatch.setattr(preflight, "_comfy_get_json", failed)
    before = _snapshot(tmp_path, generation_settings_store)
    payload = GenerationFacade().targets()
    assert payload["status"] == "blocked"
    assert payload["issues"][0]["details"]["reason"] == reason
    assert payload["next_action"]["alternative"] is None
    assert UNAVAILABLE not in payload["next_action"]["step"]
    assert _snapshot(tmp_path, generation_settings_store) == before


@pytest.mark.parametrize("installation,reason", [
    ("closed", "closed"), ("denied", "access_denied"),
    ("ambiguous", "cannot_tell_which_install"),
    ("wrong_responder", "not_comfyui"),
    ("wrong_install", "not_this_install"),
    ("incomplete", "discovery_incomplete"),
])
def test_other_first_stops_do_not_offer_install(
    no_managed_install, installation, reason, tmp_path, generation_settings_store,
):
    state, _ = no_managed_install
    state["installations"] = [installation_for(installation)]
    before = _snapshot(tmp_path, generation_settings_store)
    payload = GenerationFacade().targets(placement=URL)
    assert payload["issues"][0]["details"]["reason"] == reason
    assert payload["next_action"]["alternative"] is None
    assert _snapshot(tmp_path, generation_settings_store) == before


def test_stale_registration_keeps_repair_first_and_unavailable_alternative(
    no_managed_install, tmp_path, generation_settings_store,
):
    state, _ = no_managed_install
    state["installations"] = [installation_for("stale")]
    before = _snapshot(tmp_path, generation_settings_store)
    payload = GenerationFacade().targets()
    assert payload["issues"][0]["details"]["reason"] == "stale_registration"
    action = payload["next_action"]
    assert action["who"] == "person"
    assert action["step"] == preflight.LADDER_TEXT["stale_registration"]["step"]
    assert action["then_argv"] == RECHECK
    assert "requires_consent" not in action
    alternative = action["alternative"]
    assert alternative["available"] is False and not alternative.get("argv")
    assert UNAVAILABLE in alternative["step"] and MANUAL in alternative["step"]
    assert _snapshot(tmp_path, generation_settings_store) == before


def test_healthy_unknown_origin_is_not_an_install_offer(
    empty_linux, monkeypatch, tmp_path, generation_settings_store,
):
    monkeypatch.setattr(preflight, "_comfy_get_json", lambda url, path:
                        {"system": {"comfyui_version": "0.8"}, "devices": []}
                        if path == "/system_stats" else {"ExampleNode": {}})
    before = _snapshot(tmp_path, generation_settings_store)
    payload = GenerationFacade().targets(placement=OTHER)
    assert payload["status"] == "ready" and payload["next_action"] is None
    assert payload["target"]["python"] is None
    assert _snapshot(tmp_path, generation_settings_store) == before


@pytest.fixture
def portable_ladder(monkeypatch, scenario, case):
    state, _ = scenario
    state["installations"] = []
    state["servers"] = []
    for key, value in case.machine.environ.items():
        monkeypatch.setenv(key, value)
    # Model Windows on the CPU runner without changing pathlib's platform.
    monkeypatch.setattr(comfy_portable, "sys", SimpleNamespace(platform="win32", stderr=sys.stderr))
    monkeypatch.setattr(comfy_portable, "load_pin", lambda: case.pin)
    monkeypatch.setattr(gpu_environment, "detect_nvidia", lambda: fake_gpu("rtx4090"))
    monkeypatch.setattr(comfy_portable.shutil, "disk_usage", fake_disk_usage(30_000_000_000))
    monkeypatch.setattr(comfy_portable, "default_steps", lambda: case.fake.steps)
    return state


@pytest.mark.parametrize("reason", ["offered", "insufficient_space", "unsupported_gpu", "no_gpu"])
def test_windows_no_target_portable_offer_is_read_only(
    portable_ladder, case, reason, monkeypatch, tmp_path, generation_settings_store, capsys,
):
    from astrid.core.generation import targets

    facade = GenerationFacade()
    before = _snapshot(tmp_path, generation_settings_store)
    original = comfy_portable.build_offer(case.destination, **case.kwargs)
    assert original["status"] == "offered"
    original_argv = ["astrid", "generate", "install-comfyui", "--destination",
                     str(case.destination), "--apply", case.consent]
    if reason == "insufficient_space":
        monkeypatch.setattr(comfy_portable.shutil, "disk_usage", fake_disk_usage(1))
    elif reason in ("unsupported_gpu", "no_gpu"):
        kind = "gtx1060" if reason == "unsupported_gpu" else "none"
        monkeypatch.setattr(gpu_environment, "detect_nvidia", lambda: fake_gpu(kind))

    payload = facade.targets()
    assert payload["status"] == "blocked"
    assert payload["ladder"]["stopped_at"] == "installed"
    assert payload["ladder"]["rungs"][0]["reason"] == "no_install_found"
    assert all(rung["state"] == "unchecked" and rung["reason"] == "not_reached"
               for rung in payload["ladder"]["rungs"][1:])
    action = payload["next_action"]
    assert action["who"] == "person" and action["argv"] is None
    assert action["then_argv"] == RECHECK
    assert "requires_consent" not in action
    alternative = action["alternative"]
    assert alternative["kind"] == "separate_copy" and alternative["owner"] == "plan-94"
    assert len(payload["issues"]) == len(payload["fixes"]) == 1
    assert payload["fixes"][0]["scope"] == "attached_target"
    assert "argv" not in payload["fixes"][0]
    assert payload["fixes"][0]["details"]["guidance"] == action["step"]
    if reason == "offered":
        assert alternative["available"] is True
        assert alternative["offer"] == original
        assert alternative["requires_consent"] == "install_comfyui"
        assert alternative["apply_argv"] == original_argv
        assert str(case.destination) in action["step"]
        assert "temporary files" in action["step"] and "no cost" in action["step"]
        assert "explicitly agree" in action["step"]
    else:
        assert alternative["available"] is False
        assert alternative["reason"] == reason
        assert "apply_argv" not in alternative and "requires_consent" not in alternative
        assert "Nothing was written" in action["step"]
    assert cli.main(["targets", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == payload
    assert facade.targets() == payload
    assert _snapshot(tmp_path, generation_settings_store) == before
    assert not case.destination.exists() and targets.read_target() is None
    assert case.fake.work_calls == (0, 0)
    if reason != "offered":
        # A previously offered command cannot authorize writes after a disk
        # or hardware refusal. No transfer or placement writer may run.
        assert cli.main(original_argv[2:] + ["--json"]) == 1
        assert capsys.readouterr().out == ""
        assert _snapshot(tmp_path, generation_settings_store) == before
        assert not case.destination.exists() and targets.read_target() is None
        assert case.fake.work_calls == (0, 0)


def test_portable_offer_apply_then_ladder_compatible(
    portable_ladder, case, monkeypatch, tmp_path, generation_settings_store, capsys,
):
    from astrid.core.generation import settings, targets

    facade = GenerationFacade()
    payload = facade.targets()
    alternative = payload["next_action"]["alternative"]
    assert alternative["available"] is True
    args = alternative["apply_argv"][2:] + ["--json"]
    assert cli.main(args) == 0
    installed = json.loads(capsys.readouterr().out)
    assert installed["status"] == "installed"
    assert installed["root"] == str(case.root)
    assert installed["next_action"]["who"] == "person"
    assert case.pin["release"]["start_script"] in installed["next_action"]["text"]
    assert case.fake.work_calls == (1, 1)
    record = targets.read_target()
    assert record.layout == "portable" and record.owner == "human"
    assert record.root == str(case.root / "ComfyUI")
    endpoint = record.endpoint
    assert endpoint == installed["endpoint"]
    assert settings.placement_default() == {"kind": "attached", "endpoint": endpoint}

    # Installation/attachment is not evidence that the person started ComfyUI.
    before = _snapshot(tmp_path, generation_settings_store)
    stopped = facade.targets()
    assert stopped["status"] == "blocked"
    assert stopped["ladder"]["rungs"][0]["state"] == "observed"
    assert stopped["ladder"]["stopped_at"] == "reachable"
    assert stopped["next_action"]["alternative"] is None
    assert _snapshot(tmp_path, generation_settings_store) == before

    calls = []

    def probe(url, path):
        assert url == endpoint
        calls.append(path)
        if path == "/system_stats":
            return {"system": {"comfyui_version": "0.8"}, "devices": []}
        assert path == "/object_info"
        return {"ExampleNode": {}}

    monkeypatch.setattr(preflight, "_comfy_get_json", probe)
    ready = facade.targets()
    assert ready["status"] == "ready" and ready["next_action"] is None
    assert ready["ladder"]["through"] == "compatible"
    assert ready["ladder"]["stopped_at"] is None
    assert [rung["state"] for rung in ready["ladder"]["rungs"]] == [
        "observed", "observed", "observed", "observed", "unchecked", "unchecked", "unchecked",
    ]
    assert ready["ladder"]["rungs"][2]["observation"]["tied_to_install"] is False
    assert ready["target"]["endpoint"] == endpoint
    assert ready["placement"]["resolved"] == {"kind": "attached", "endpoint": endpoint}
    assert ready["issues"] == ready["fixes"] == []
    assert calls == ["/system_stats", "/object_info"]
    assert _snapshot(tmp_path, generation_settings_store) == before
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "already_installed"
    assert _snapshot(tmp_path, generation_settings_store) == before
    assert case.fake.work_calls == (1, 1)

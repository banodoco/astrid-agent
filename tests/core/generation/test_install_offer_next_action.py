"""94-F: Release 16's unavailable install offer and manual setup route."""
import copy
import json

import pytest

from astrid.core import engine_cli
from astrid.core.generation import cli, comfy_portable, gpu_environment, preflight
from astrid.sdk.generation import GenerationFacade
from tests.core.generation.environment_states import snapshot
from tests.core.generation.test_desktop_rungs import installation_for
from tests.core.generation.test_generate_targets_desktop import OTHER, URL, scenario


UNAVAILABLE = "Managed ComfyUI install is not available in Release 16."
MANUAL = "manually install and start your own ComfyUI"
RECHECK = ["astrid", "generate", "targets", "--placement", "auto"]


def _snapshot(path, store):
    return snapshot(path), copy.deepcopy(store.documents), copy.deepcopy(store.receipts)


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

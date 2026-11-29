"""R93-C: actual public CLI and SDK producer payloads, with no implicit writes."""
import copy
import json
import threading
from contextlib import ExitStack
from pathlib import Path
from urllib.error import URLError

import pytest

from astrid.core.generation import cli, desktop_install, placement, preflight, settings, targets
from astrid.core.generation.backends.comfy_target import ComfyTargetClient
from astrid.core.generation.backends import comfy_target
from astrid.packs.vibecomfy import local
from astrid.sdk.generation import GenerationFacade, GenerationInputError
from tests.core.generation.test_desktop_rungs import (
    INSTALLATION_DENIAL_CASES, INCONCLUSIVE_PROBE_CASES, denied_installation_for,
    inconclusive_installation_for, installation_for,
)
from tests.test_ladder_skill_wiring import MIRROR, SETUP, setup_first_image_argv
from tests.packs.test_vibecomfy_local import (
    loopback_observation_server, record_real_connections, refusing_loopback_endpoint,
    set_loopback_environment_proxy,
)


URL = "http://127.0.0.1:8000"
OTHER = "http://127.0.0.1:8188"


@pytest.fixture
def scenario(monkeypatch, tmp_path, generation_settings_store):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.delenv("VIBECOMFY_COMFYUI_URL", raising=False)
    monkeypatch.setattr(preflight, "_platform", lambda: "win32")
    state = {"installations": [installation_for("running")], "servers": [], "errors": [],
             "pinokio": {"available": False, "home": None}}
    calls = []

    def scan(ports):
        assert ports == [8188, 8000]
        return copy.deepcopy(state)

    def probe(url, path):
        calls.append((url, path))
        if path == "/object_info":
            return {"ExampleNode": {}}
        raise ConnectionRefusedError("no responder")

    def absent(*args, **kwargs):
        raise ConnectionRefusedError("no Pinokio")

    monkeypatch.setattr(local, "scan", scan)
    monkeypatch.setattr(local, "_get_json", absent)
    # The bounded original-endpoint observation now uses the audited opener.
    monkeypatch.setattr("astrid.core.generation.backends.comfy_target.open_comfy_http", absent)
    monkeypatch.setattr(desktop_install, "observe_installations",
                        lambda **kw: copy.deepcopy(state["installations"]))
    monkeypatch.setattr(preflight, "_comfy_get_json", probe)
    return state, calls


def assert_no_writes(store, tmp_path, before=None):
    if before is None:
        before = {}
    assert store.documents == before
    assert not (tmp_path / ".vibecomfy").exists()


@pytest.mark.parametrize("case,reason", [
    ("running", None), ("closed", "closed"), ("stale", "stale_registration"),
    ("wrong_responder", "not_comfyui"), ("wrong_install", "not_this_install"),
    ("denied", "access_denied"), ("ambiguous", "cannot_tell_which_install"),
    ("incomplete", "discovery_incomplete"),
])
def test_bound_sdk_and_cli_payload(case, reason, scenario, tmp_path, generation_settings_store, capsys):
    state, calls = scenario
    state["installations"] = [installation_for(case)]
    payload = GenerationFacade().targets(placement=URL)
    assert cli.main(["targets", "--placement", URL, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == payload
    assert payload["target"]["endpoint"] == URL
    assert payload["placement"] == {"resolved": {"kind": "attached", "endpoint": URL}, "source": "request"}
    assert payload["ladder"]["through"] == "compatible"
    if reason is None:
        assert payload["status"] == "ready" and payload["next_action"] is None
        assert "not been checked" in payload["summary"]
        assert calls == [(URL, "/object_info")] * 2
    else:
        assert payload["status"] == "blocked"
        assert len(payload["issues"]) == len(payload["fixes"]) == 1
        assert payload["issues"][0]["details"]["reason"] == reason
        assert "requires_consent" not in payload["next_action"]
        assert (payload["next_action"]["alternative"] is not None) == (case == "stale")
        assert calls == []
    assert_no_writes(generation_settings_store, tmp_path)


@pytest.mark.parametrize("case", INSTALLATION_DENIAL_CASES)
@pytest.mark.parametrize("selector", [URL, "auto"])
def test_installation_denial_public_payload_and_no_writes(
    case, selector, scenario, tmp_path, generation_settings_store, monkeypatch, capsys,
):
    state, calls = scenario
    state["installations"] = [denied_installation_for(case, tmp_path, monkeypatch)]
    before = copy.deepcopy((generation_settings_store.documents, generation_settings_store.receipts))
    facade = GenerationFacade()
    payload = facade.targets(placement=selector)
    assert payload == facade.targets(placement=selector)
    assert cli.main(["targets", "--placement", selector, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == payload
    assert payload["target"]["endpoint"] == URL
    assert payload["placement"]["source"] == ("discovery" if selector == "auto" else "request")
    assert payload["status"] == "blocked"
    assert payload["ladder"]["stopped_at"] == "installed"
    rungs = payload["ladder"]["rungs"]
    assert rungs[0]["state"] == "unchecked" and rungs[0]["observation"] is None
    assert rungs[0]["reason"] == "installation_access_denied"
    assert all(rung["state"] == "unchecked" and rung["reason"] == "not_reached"
               for rung in rungs[1:])
    assert len(payload["issues"]) == len(payload["fixes"]) == 1
    assert payload["issues"][0]["details"]["reason"] == "installation_access_denied"
    action = payload["next_action"]
    assert action["who"] == "agent"
    assert action["argv"] == ["astrid", "generate", "targets", "--placement", selector]
    assert action["alternative"] is None and "requires_consent" not in action
    assert payload["fixes"][0]["scope"] == "read_only"

    # No bound or discovered path can save an unverified denied installation.
    message = "explicit target" if selector == "auto" else "installation_access_denied"
    with pytest.raises(GenerationInputError, match=message):
        facade.targets(placement=selector, save=True)
    assert calls == []
    assert (generation_settings_store.documents, generation_settings_store.receipts) == before
    assert_no_writes(generation_settings_store, tmp_path, before[0])


@pytest.fixture
def empty_discovery_http(monkeypatch, tmp_path, generation_settings_store):
    """Inject only the earlier empty scan/Comfy checks; Pinokio uses real HTTP."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.delenv("VIBECOMFY_COMFYUI_URL", raising=False)
    monkeypatch.setattr(preflight, "_platform", lambda: "win32")
    state = {"installations": [], "servers": [], "errors": [],
             "pinokio": {"available": False, "home": None}}

    def scan(ports):
        assert ports == [8188, 8000]
        return copy.deepcopy(state)

    def refused(url, path):
        assert url in (URL, OTHER) and path == "/system_stats"
        raise ConnectionRefusedError("earlier Comfy observation")

    monkeypatch.setattr(local, "scan", scan)
    monkeypatch.setattr(desktop_install, "observe_installations", lambda **kwargs: [])
    monkeypatch.setattr(preflight, "_comfy_get_json", refused)
    return state


def _assert_pinokio_incomplete(payload, store, tmp_path):
    assert payload["status"] == "blocked"
    assert payload["issues"][0]["details"]["reason"] == "discovery_incomplete"
    assert payload["ladder"]["stopped_at"] == "installed"
    assert payload["ladder"]["rungs"][0]["state"] == "unchecked"
    assert len(payload["issues"]) == len(payload["fixes"]) == 1
    assert payload["next_action"]["alternative"] is None
    assert "requires_consent" not in payload["next_action"]
    assert store.receipts == {}
    assert_no_writes(store, tmp_path)


@pytest.mark.parametrize("destination", ["refusing", "responding"])
def test_empty_discovery_redirect_is_incomplete_without_destination_request(
    destination, empty_discovery_http, monkeypatch, generation_settings_store, tmp_path, capsys,
):
    with ExitStack() as stack:
        target = stack.enter_context(refusing_loopback_endpoint() if destination == "refusing"
                                     else loopback_observation_server(payload={"home": "/other"}))
        source = stack.enter_context(loopback_observation_server(redirect_to=target.url))
        monkeypatch.setattr(local, "_PINOKIO_INFO_URL", source.url + "/pinokio/info")
        connections = record_real_connections(monkeypatch)
        payload = GenerationFacade().targets()
        _assert_pinokio_incomplete(payload, generation_settings_store, tmp_path)
        assert cli.main(["targets", "--json"]) == 0
        assert json.loads(capsys.readouterr().out) == payload
        with pytest.raises(GenerationInputError, match="explicit target"):
            GenerationFacade().targets(save=True)
        assert_no_writes(generation_settings_store, tmp_path)
        assert source.requests == ["/pinokio/info"] * 2
        assert target.requests == []
        assert connections == [("127.0.0.1", source.port)] * 2


def test_empty_discovery_direct_refusal_ignores_proxy_and_retains_no_write_offer(
    empty_discovery_http, monkeypatch, generation_settings_store, tmp_path,
):
    with refusing_loopback_endpoint() as original, loopback_observation_server(payload={}) as proxy:
        set_loopback_environment_proxy(monkeypatch, proxy.url)
        monkeypatch.setattr(local, "_PINOKIO_INFO_URL", original.url + "/pinokio/info")
        connections = record_real_connections(monkeypatch)
        payload = GenerationFacade().targets()
        assert payload["issues"][0]["details"]["reason"] == "no_install_found"
        assert payload["next_action"]["alternative"]["owner"] == "plan-94"
        assert payload["next_action"]["alternative"]["available"] is False
        assert proxy.requests == []
        assert connections == [("127.0.0.1", original.port)]
        assert_no_writes(generation_settings_store, tmp_path)


@pytest.mark.parametrize("drip", ["headers", "body"])
def test_empty_discovery_slow_transport_respects_pinokio_budget(
    drip, empty_discovery_http, monkeypatch, generation_settings_store, tmp_path,
):
    with loopback_observation_server(drip=drip) as source:
        monkeypatch.setattr(local, "_PINOKIO_INFO_URL", source.url + "/pinokio/info")
        result, done = {}, threading.Event()

        def inspect():
            try:
                result["payload"] = GenerationFacade().targets()
            finally:
                done.set()

        caller = threading.Thread(target=inspect, daemon=True)
        caller.start()
        try:
            assert source.started.wait(2)
            assert done.wait(local._PINOKIO_SCAN_BUDGET_SECONDS + 0.3)
            assert not source.release.is_set()
            _assert_pinokio_incomplete(result["payload"], generation_settings_store, tmp_path)
            assert source.requests == ["/pinokio/info"]
        finally:
            source.release.set()
            caller.join(timeout=2)
            assert not caller.is_alive()
    assert local._PINOKIO_SCAN_LOCK.acquire(timeout=2)
    local._PINOKIO_SCAN_LOCK.release()


def test_empty_discovery_does_not_retry_while_scan_worker_is_outstanding(
    empty_discovery_http, monkeypatch, generation_settings_store, tmp_path,
):
    with loopback_observation_server(drip="body") as source:
        monkeypatch.setattr(local, "_PINOKIO_INFO_URL", source.url + "/pinokio/info")
        assert local._bounded_pinokio_discovery(set()) == (None, {}, [], [])
        assert source.started.is_set() and local._PINOKIO_SCAN_LOCK.locked()
        done, payloads = threading.Event(), []

        def inspect():
            try:
                for _ in range(5):
                    payloads.append(GenerationFacade().targets())
            finally:
                done.set()

        caller = threading.Thread(target=inspect, daemon=True)
        caller.start()
        try:
            assert done.wait(local._PINOKIO_SCAN_BUDGET_SECONDS)
            assert len(payloads) == 5
            for payload in payloads:
                _assert_pinokio_incomplete(payload, generation_settings_store, tmp_path)
            assert source.requests == ["/pinokio/info"]
            assert not source.release.is_set() and local._PINOKIO_SCAN_LOCK.locked()
        finally:
            source.release.set()
            caller.join(timeout=2)
            assert not caller.is_alive()
    assert local._PINOKIO_SCAN_LOCK.acquire(timeout=2)
    local._PINOKIO_SCAN_LOCK.release()


@pytest.mark.parametrize("error", [
    TimeoutError("timeout"), PermissionError("denied"), OSError("unknown"),
    URLError(TimeoutError("timeout")), URLError(PermissionError("denied")),
    URLError(OSError("unknown")),
])
def test_empty_discovery_optional_failure_preserves_incomplete_and_no_writes(
    error, empty_discovery_http, monkeypatch, generation_settings_store, tmp_path,
):
    def fail(request, *, timeout):
        raise error

    monkeypatch.setattr(comfy_target, "open_comfy_http", fail)
    _assert_pinokio_incomplete(GenerationFacade().targets(), generation_settings_store, tmp_path)


def test_unbound_attach_proposal_repeated_decline_and_explicit_yes(
    scenario, tmp_path, generation_settings_store, capsys, monkeypatch,
):
    facade = GenerationFacade()
    before = copy.deepcopy(generation_settings_store.documents)
    first = facade.targets()
    assert first["placement"]["source"] == "discovery"
    assert first["target"]["endpoint"] == URL
    action = first["next_action"]
    assert action["who"] == "agent" and action["requires_consent"] == "attach_existing"
    assert action["argv"] == ["astrid", "generate", "settings", "set", "placement", URL]
    assert first["ladder"]["through"] == "compatible"
    assert first == facade.targets()  # refusal = do not run the offered command
    assert cli.main(["targets", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == first
    assert_no_writes(generation_settings_store, tmp_path, before)

    # A fresh affirmative choice invokes the real existing placement writer.
    class Client:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    monkeypatch.setattr(cli, "_open_client", lambda: Client())
    monkeypatch.setattr(settings, "transport_of", lambda client: generation_settings_store)
    assert cli.main(action["argv"][2:]) == 0
    capsys.readouterr()
    assert generation_settings_store.documents["generation"][0]["placement"]["endpoint"] == URL
    bound = facade.targets()
    assert bound["placement"]["source"] == "settings" and bound["next_action"] is None
    assert bound["target"]["endpoint"] == placement.resolve_placement().endpoint == URL
    assert not (tmp_path / ".vibecomfy").exists()


def test_manual_open_reprobe_is_same_address_and_does_not_attach(scenario, generation_settings_store, tmp_path, capsys):
    state, calls = scenario
    state["installations"] = [installation_for("closed")]
    first = GenerationFacade().targets()
    action = first["next_action"]
    assert first["issues"][0]["details"]["reason"] == "closed"
    assert action["who"] == "person"
    assert action["then_argv"] == ["astrid", "generate", "targets", "--placement", URL]
    assert action["alternative"] is None
    assert calls == []
    state["installations"] = [installation_for("running")]
    assert cli.main(action["then_argv"][2:] + ["--json"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["target"]["endpoint"] == URL
    assert second["status"] == "ready" and second["next_action"] is None
    assert calls == [(URL, "/object_info")]
    assert_no_writes(generation_settings_store, tmp_path)


def test_multiple_running_choices_never_offer_attach(scenario, tmp_path, generation_settings_store):
    state, _ = scenario
    state["servers"] = [{"url": OTHER, "folder_paths": {"custom_nodes": ["/portable/custom_nodes"]}}]
    payload = GenerationFacade().targets()
    assert payload["issues"][0]["details"]["reason"] == "several_installs"
    action = payload["next_action"]
    assert action["who"] == "person" and action["argv"] is None and action["alternative"] is None
    assert {row["endpoint"] for row in action["choices"]} == {URL, OTHER}
    assert all(row["label"] for row in action["choices"])
    assert "requires_consent" not in action
    assert_no_writes(generation_settings_store, tmp_path)


@pytest.mark.parametrize("case", ["wrong_install", "wrong_responder", "ambiguous", "incomplete"])
def test_explicit_save_refuses_unidentified(case, scenario, generation_settings_store, tmp_path):
    state, _ = scenario
    state["installations"] = [installation_for(case)]
    with pytest.raises(GenerationInputError, match="unidentified ComfyUI"):
        GenerationFacade().targets(placement=URL, save=True)
    assert_no_writes(generation_settings_store, tmp_path)


def test_explicit_legacy_save_closed_retains_prior_semantics(scenario, generation_settings_store, tmp_path):
    state, _ = scenario
    state["installations"] = [installation_for("closed")]
    payload = GenerationFacade().targets(placement=URL, save=True)
    assert payload["issues"][0]["details"]["reason"] == "closed"
    assert targets.read_target().endpoint == URL
    assert generation_settings_store.documents == {}


def test_save_cannot_bind_discovered_candidate(scenario, generation_settings_store, tmp_path):
    with pytest.raises(GenerationInputError, match="explicit target"):
        GenerationFacade().targets(save=True)
    assert_no_writes(generation_settings_store, tmp_path)


@pytest.mark.parametrize("failure,reason,offer", [
    (ConnectionRefusedError, "no_install_found", True),
    (TimeoutError, "timeout", False),
    (PermissionError, "access_denied", False),
    (OSError, "discovery_incomplete", False),
])
def test_absence_requires_complete_positive_observations(
    failure, reason, offer, scenario, monkeypatch, generation_settings_store, tmp_path, capsys,
):
    state, _ = scenario
    state["installations"] = []
    monkeypatch.setattr(preflight, "_comfy_get_json", lambda *args: (_ for _ in ()).throw(failure("probe")))
    payload = GenerationFacade().targets()
    assert payload["issues"][0]["details"]["reason"] == reason
    assert (payload["next_action"]["alternative"] is not None) is offer
    if offer:
        assert payload["next_action"]["alternative"]["owner"] == "plan-94"
        assert payload["next_action"]["alternative"]["available"] is False
        assert payload["next_action"]["then_argv"][-1] == "auto"
    assert cli.main(["targets", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == payload
    assert_no_writes(generation_settings_store, tmp_path)


def test_scan_error_never_becomes_absence(scenario, generation_settings_store, tmp_path):
    state, _ = scenario
    state["installations"] = []
    state["errors"] = [{"port": 8188, "endpoint": "/system_stats", "error": "unresolved"}]
    payload = GenerationFacade().targets()
    assert payload["issues"][0]["details"]["reason"] == "discovery_incomplete"
    assert payload["next_action"]["alternative"] is None
    assert_no_writes(generation_settings_store, tmp_path)


def test_explicit_url_unknown_filesystem_identity(scenario, monkeypatch, generation_settings_store, tmp_path):
    state, _ = scenario
    state["installations"] = []
    monkeypatch.setattr(preflight, "_comfy_get_json",
                        lambda url, path: {"system": {"comfyui_version": "0.8"}, "devices": []}
                        if path == "/system_stats" else {"ExampleNode": {}})
    payload = GenerationFacade().targets(placement=OTHER)
    assert payload["status"] == "ready" and payload["next_action"] is None
    assert payload["target"]["root"] is None and payload["target"]["python"] is None
    assert payload["target"]["layout"] == "unknown"
    assert payload["ladder"]["rungs"][2]["observation"]["tied_to_install"] is False
    assert_no_writes(generation_settings_store, tmp_path)


def test_inspect_and_execution_agree_on_precedence(
    scenario, monkeypatch, generation_settings_store, tmp_path,
):
    state, _ = scenario
    state["installations"] = []
    cfg = targets.config_path()
    cfg.parent.mkdir()
    cfg.write_text('[comfyui]\nurl = "http://127.0.0.1:18001"\n')
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "vibecomfy.toml").write_text('[comfyui]\nurl = "http://127.0.0.1:18002"\n')
    settings.set_placement("http://127.0.0.1:18003")
    monkeypatch.setenv("VIBECOMFY_COMFYUI_URL", "http://127.0.0.1:18004")
    facade = GenerationFacade()

    def check(selector, source, endpoint):
        result = facade.targets(placement=selector, project_root=repo)
        assert result["placement"]["source"] == source
        assert result["target"]["endpoint"] == endpoint
        assert placement.resolve_placement(placement.request_from_selector(selector), repo=repo).endpoint == endpoint

    check("http://127.0.0.1:18005", "request", "http://127.0.0.1:18005")
    check("auto", "env", "http://127.0.0.1:18004")
    monkeypatch.delenv("VIBECOMFY_COMFYUI_URL")
    check("auto", "settings", "http://127.0.0.1:18003")
    settings.unset_placement()
    check("auto", "repo", "http://127.0.0.1:18002")
    (repo / "vibecomfy.toml").unlink()
    check("auto", "global", "http://127.0.0.1:18001")


@pytest.mark.parametrize("case,default_kind,default_endpoint", [
    ("manual_open", "local", None),
    ("linux_choice", "attached", OTHER),
])
def test_setup_first_image_uses_rechecked_endpoint(
    case, default_kind, default_endpoint, scenario, monkeypatch, tmp_path,
    generation_settings_store,
):
    state, calls = scenario
    facade = GenerationFacade()

    def fallback_probe(self, path, *args, **kwargs):
        assert self.target.url == OTHER and path == "/system_stats"
        if case == "manual_open":
            raise ConnectionRefusedError("8188 is closed")
        return {"system": {"comfyui_version": "0.8"}, "devices": []}

    monkeypatch.setattr(ComfyTargetClient, "request_json", fallback_probe)
    if case == "manual_open":
        state["installations"] = [installation_for("closed")]
        first = facade.targets()
        assert first["next_action"]["who"] == "person"
        assert first["next_action"]["then_argv"] == [
            "astrid", "generate", "targets", "--placement", URL,
        ]
        state["installations"] = [installation_for("running")]
        selector = first["next_action"]["then_argv"][-1]
    else:
        monkeypatch.setattr(preflight, "_platform", lambda: "linux")
        state["installations"] = []
        state["servers"] = [{"url": endpoint} for endpoint in (URL, OTHER)]

        def probe(url, path):
            calls.append((url, path))
            assert url == URL
            if path == "/system_stats":
                return {"system": {"comfyui_version": "0.8"}, "devices": []}
            assert path == "/object_info"
            return {"ExampleNode": {}}

        monkeypatch.setattr(preflight, "_comfy_get_json", probe)
        first = facade.targets()
        action = first["next_action"]
        assert action["who"] == "person"
        assert {choice["endpoint"] for choice in action["choices"]} == {URL, OTHER}
        selector = next(choice["endpoint"] for choice in action["choices"]
                        if choice["endpoint"] == URL)

    checked = facade.targets(placement=selector)
    assert checked["target"]["endpoint"] == URL
    assert checked["status"] == "ready" and checked["next_action"] is None
    assert checked["placement"]["source"] == "request"
    assert calls and all(url == URL for url, _ in calls)
    assert_no_writes(generation_settings_store, tmp_path)

    # The old guide omitted --placement: witness the actual wrong default.
    default = placement.resolve_placement()
    assert (default.kind, default.endpoint) == (default_kind, default_endpoint)
    for guide in (SETUP, MIRROR):
        parsed = cli._parser().parse_args(
            setup_first_image_argv(guide, checked["target"]["endpoint"]))
        assert parsed.modality == "image"
        resolved = placement.resolve_placement(placement.request_from_selector(parsed.placement))
        assert (resolved.kind, resolved.endpoint) == ("attached", URL)
        assert placement.resolve_placement() == default
        assert_no_writes(generation_settings_store, tmp_path)
    assert generation_settings_store.receipts == {}


def test_setup_declined_attachment_keeps_execution_default(
    scenario, monkeypatch, generation_settings_store, tmp_path,
):
    def absent(self, path, *args, **kwargs):
        assert self.target.url == OTHER and path == "/system_stats"
        raise ConnectionRefusedError("8188 is closed")

    monkeypatch.setattr(ComfyTargetClient, "request_json", absent)
    before = placement.resolve_placement()
    assert (before.kind, before.endpoint) == ("local", None)
    facade = GenerationFacade()
    proposed = facade.targets()
    assert proposed["target"]["endpoint"] == URL
    assert proposed["next_action"]["requires_consent"] == "attach_existing"
    # Decline: do not execute the offered writer, or generate on another route.
    assert facade.targets() == proposed
    assert placement.resolve_placement() == before
    assert_no_writes(generation_settings_store, tmp_path)
    assert generation_settings_store.receipts == {}


@pytest.mark.parametrize("case", INCONCLUSIVE_PROBE_CASES)
@pytest.mark.parametrize("selector", ["auto", URL])
def test_inconclusive_desktop_public_retry_and_unchanged_placement(
    case, selector, scenario, monkeypatch, tmp_path, generation_settings_store, capsys,
):
    state, calls = scenario
    state["installations"] = [inconclusive_installation_for(case)]

    def absent(self, path, *args, **kwargs):
        assert self.target.url == OTHER and path == "/system_stats"
        raise ConnectionRefusedError("8188 is closed")

    monkeypatch.setattr(ComfyTargetClient, "request_json", absent)
    # Explicit inspection must also leave a previously selected default alone.
    if selector == URL:
        settings.set_placement(OTHER)
    default = placement.resolve_placement()
    assert (default.kind, default.endpoint) == (
        ("attached", OTHER) if selector == URL else ("local", None)
    )
    before = copy.deepcopy((generation_settings_store.documents, generation_settings_store.receipts))
    facade = GenerationFacade()
    payload = facade.targets(placement=selector)
    assert cli.main(["targets", "--placement", selector, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == payload
    assert payload["target"]["endpoint"] == URL
    assert payload["placement"]["source"] == ("discovery" if selector == "auto" else "request")
    assert payload["status"] == "blocked"
    assert payload["ladder"]["stopped_at"] == "reachable"
    assert len(payload["issues"]) == len(payload["fixes"]) == 1
    assert payload["issues"][0]["details"]["reason"] == "discovery_incomplete"
    assert "inconclusive" in payload["summary"]
    assert "closed" not in payload["summary"].lower()
    action = payload["next_action"]
    assert action == {
        "who": "person", "step": "Ask me to retry the Desktop check.",
        "argv": None, "then_argv": ["astrid", "generate", "targets", "--placement", URL],
        "alternative": None, "choices": None,
    }
    assert facade.targets(placement=action["then_argv"][-1])["next_action"] == action
    message = "explicit target" if selector == "auto" else "discovery_incomplete"
    with pytest.raises(GenerationInputError, match=message):
        facade.targets(placement=selector, save=True)
    assert calls == []
    assert placement.resolve_placement() == default
    assert (generation_settings_store.documents, generation_settings_store.receipts) == before
    assert_no_writes(generation_settings_store, tmp_path, before[0])

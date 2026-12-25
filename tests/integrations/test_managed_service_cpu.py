"""Plan 25 API2. Both managed requests complete through the real actions and the C25-03 store.

The provider is a $0 interception: the real adapters run against a request/response
fixture over the shared ``HttpClient``, and the only credential present is the
fixture one. Everything else is real — the catalogue rows, ``FalBackend`` /
``WavespeedBackend`` submit and poll code, ``astrid.core.util.http``'s split
submit/poll, the host-issued approval, the host attempt journal and the local
publication of the verified bytes. No real network is reachable: an unexpected
request fails the case.

The host's own enforcement (route and credential binding, and the observable
broker) is exercised separately, including a cross-provider route that must see
zero contact.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from astrid.core.execution import managed_service
from astrid.core.execution.managed_service import (
    ManagedProviderTransport,
    ManagedServiceRefused,
    bind_environment,
    complete_step,
    confirm_cancel,
    issue_for_request,
    stop_wait,
)
from astrid.core.execution.machine_attempts import SubmissionUncertain
from astrid.core.execution.remote_step import RemoteStepRefused
from astrid.core.generation.backends import fal, wavespeed
from astrid.core.model_catalog.registry import ModelRegistry
from astrid.core.util.http import HttpClient

pytestmark = pytest.mark.integration  # the host boundary and the real action adapters run together

FAL_KEY = "fixture-fal-key"
WAVESPEED_KEY = "fixture-wavespeed-key"
IDENTITY = {"project_id": "managed-project", "task_id": "managed-task",
            "attempt_id": "managed-attempt", "fence": 3}


class Provider:
    """What the paid service accepted outlives any host process."""

    def __init__(self, *, lose_submit_response: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.accepted: dict[str, dict[str, Any]] = {}
        self.lose_submit_response = lose_submit_response
        self.cancelled: list[str] = []

    def authorize(self, request) -> bool:
        return request.get_header("Authorization") in (f"Key {FAL_KEY}", f"Bearer {WAVESPEED_KEY}")


@pytest.fixture
def host_state(tmp_path, monkeypatch):
    """A private host state root holding the approval records and the attempt journal.

    Only the two fixture credentials exist; the adapters resolve them the way a
    host-injected child would, and an unexpected provider request fails the case.
    """
    root = tmp_path / "host-state"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(root))
    monkeypatch.setenv("FAL_KEY", FAL_KEY)
    monkeypatch.setenv("WAVESPEED_API_KEY", WAVESPEED_KEY)
    return root


def _fal_transport(provider: Provider, media: bytes):
    def transport(request):
        provider.calls.append({"method": request.method, "url": request.full_url})
        assert provider.authorize(request), "only the fixture credential may reach the provider"
        if request.method == "POST" and request.full_url == "https://queue.fal.run/fal-ai/flux/dev":
            call_id = "flux-offline-call-1"
            provider.accepted[call_id] = json.loads(request.data.decode())
            if provider.lose_submit_response:
                raise ConnectionError("lost acknowledgement")
            return 200, json.dumps({
                "request_id": call_id,
                "status_url": f"https://queue.fal.run/fal-ai/flux/dev/requests/{call_id}/status",
                "response_url": f"https://queue.fal.run/fal-ai/flux/dev/requests/{call_id}",
            }).encode()
        if request.method == "GET" and "/requests/flux-offline-call-1/status" in request.full_url:
            return 200, json.dumps({"status": "COMPLETED"}).encode()
        if request.method == "GET" and request.full_url.endswith("/requests/flux-offline-call-1"):
            return 200, json.dumps({"images": [{"url": "https://cdn.example/flux-offline.png"}]}).encode()
        if request.method == "GET" and request.full_url == "https://cdn.example/flux-offline.png":
            return 200, media
        raise AssertionError(f"unexpected offline request: {request.method} {request.full_url}")

    return transport


def _wavespeed_transport(provider: Provider, media: bytes):
    submit_url = "https://api.wavespeed.ai/api/v3/minimax/music-3.0"
    result_url = "https://api.wavespeed.ai/api/v3/predictions/music-offline-call-1/result"

    def transport(request):
        provider.calls.append({"method": request.method, "url": request.full_url})
        assert provider.authorize(request), "only the fixture credential may reach the provider"
        if request.method == "POST" and request.full_url == submit_url:
            call_id = "music-offline-call-1"
            provider.accepted[call_id] = json.loads(request.data.decode())
            if provider.lose_submit_response:
                raise ConnectionError("lost acknowledgement")
            return 200, json.dumps({"data": {"id": call_id, "status": "created",
                                             "urls": {"get": result_url}}}).encode()
        if request.method == "GET" and request.full_url == result_url:
            return 200, json.dumps({"data": {"id": "music-offline-call-1", "status": "completed",
                                             "outputs": ["https://cdn.example/music-offline.mp3"]}}).encode()
        if request.method == "GET" and request.full_url == "https://cdn.example/music-offline.mp3":
            return 200, media
        raise AssertionError(f"unexpected offline request: {request.method} {request.full_url}")

    return transport


def _bound(host_state: Path, *, provider: str, inputs: dict[str, Any]) -> managed_service.BoundStep:
    """Issue one host approval for a request and bind it from the child environment."""
    fragment = issue_for_request(inputs=inputs, identity=IDENTITY, account_id="fixture-account")
    assert managed_service.MANAGED_STEP_ENV in fragment
    bound = bind_environment(fragment)
    assert bound is not None
    assert bound.step.approval.provider == provider
    return bound


def _journal_rows(host_state: Path, table: str) -> list[tuple]:
    database = host_state / "machine-attempts" / "attempts.sqlite3"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
        return [tuple(row) for row in db.execute(f"SELECT * FROM {table}")]


def test_fal_image_completes_through_the_real_action_with_one_submit_and_one_asset(host_state, tmp_path):
    media = b"\x89PNG\r\n\x1a\nsynthetic-managed-fal-media"
    provider = Provider()
    entry, mode_spec = ModelRegistry.load_default().get_by_mode("flux-dev", "t2i")
    assert mode_spec.backends["cloud"].endpoint == "fal-ai/flux/dev"

    bound = _bound(host_state, provider="fal", inputs={
        "execution": "cloud", "model": "flux-dev", "mode": "t2i",
        "prompt": "a serene mountain lake at dawn", "seed": 42, "size": "1024x1024",
        "guidance_scale": 3.5, "steps": 20,
    })
    client = HttpClient(transport=_fal_transport(provider, media))
    result = fal.FalBackend(client=client).generate(
        entry, "t2i", dict(bound.step.approval.outbound), tmp_path / "out", managed=bound,
    )

    submits = [call for call in provider.calls if call["method"] == "POST"]
    assert len(submits) == 1 and submits[0]["url"] == "https://queue.fal.run/fal-ai/flux/dev"
    # The provider received exactly the approved outbound fields.
    assert provider.accepted == {"flux-offline-call-1": dict(bound.step.approval.outbound)}
    assert result.request_id == "flux-offline-call-1"
    assert len(result.image_paths) == 1
    assert result.image_paths[0].read_bytes() == media
    # One submission is acknowledged durably in the host store, before the poll.
    assert _journal_rows(host_state, "attempts")[0][4] == "flux-offline-call-1"
    # The approval binds the credential, the endpoint and the cost.
    approval = bound.step.approval
    assert approval.provider == "fal" and approval.operation == "flux-dev.t2i"
    assert approval.operation_usd_micros == 25_000


def test_wavespeed_music_completes_through_the_real_action_with_only_one_credential(host_state, tmp_path):
    media = b"ID3\x03\x00synthetic-managed-wavespeed-media"
    provider = Provider()
    entry, mode_spec = ModelRegistry.load_default().get_by_mode("minimax-music-3.0", "music")
    assert mode_spec.backends["wavespeed"].endpoint == "https://api.wavespeed.ai/api/v3/minimax/music-3.0"

    bound = _bound(host_state, provider="wavespeed", inputs={
        "execution": "wavespeed", "model": "minimax-music-3.0", "mode": "music",
        "prompt": "upbeat synth-pop chorus",
        "lyrics_prompt": "[verse] softly the world begins to breathe", "instrumental": False,
    })
    client = HttpClient(transport=_wavespeed_transport(provider, media))
    result = wavespeed.WavespeedBackend(client=client).generate(
        entry, "music", dict(bound.step.approval.outbound), tmp_path / "out", managed=bound,
    )

    assert provider.accepted == {"music-offline-call-1": {
        "prompt": "upbeat synth-pop chorus",
        "lyrics": "[verse] softly the world begins to breathe",
        "is_instrumental": False,
    }}
    assert result.request_id == "music-offline-call-1"
    assert result.image_paths[0].read_bytes() == media
    assert _journal_rows(host_state, "attempts")[0][4] == "music-offline-call-1"
    assert bound.step.approval.operation_usd_micros == 150_000
    assert bound.step.approval.provider == "wavespeed"


def test_a_lost_submit_acknowledgement_stays_uncertain_with_no_resubmit_or_import(host_state, tmp_path):
    media = b"\x89PNG\r\n\x1a\nnever-imported"
    provider = Provider(lose_submit_response=True)
    entry, _spec = ModelRegistry.load_default().get_by_mode("flux-dev", "t2i")
    bound = _bound(host_state, provider="fal", inputs={
        "execution": "cloud", "model": "flux-dev", "mode": "t2i", "prompt": "lost", "seed": 1,
    })

    def submit_fn(fields):
        return fal.fal_submit(HttpClient(transport=_fal_transport(provider, media)),
                              "fal-ai/flux/dev", dict(fields), FAL_KEY)["request_id"]

    transport = ManagedProviderTransport(provider="fal", operation="flux-dev.t2i",
                                         submit_fn=submit_fn, poll_fn=lambda _call: {"images": []})
    with pytest.raises(SubmissionUncertain):
        complete_step(bound.step, bound.journal, transport,
                      outbound=dict(bound.step.approval.outbound), input_digests=bound.input_digests)
    # The provider may hold the call, but the host never recorded or imported it: no resubmit.
    assert len([call for call in provider.calls if call["method"] == "POST"]) == 1
    assert _journal_rows(host_state, "attempts")[0][4] is None
    assert not list(tmp_path.glob("**/*.png"))


def test_restart_resumes_by_call_id_with_one_submission_and_one_imported_asset(host_state, tmp_path):
    media = b"\x89PNG\r\n\x1a\nresumed-media"
    provider = Provider()
    entry, _spec = ModelRegistry.load_default().get_by_mode("flux-dev", "t2i")
    bound = _bound(host_state, provider="fal", inputs={
        "execution": "cloud", "model": "flux-dev", "mode": "t2i", "prompt": "resume", "seed": 7,
    })
    client = HttpClient(transport=_fal_transport(provider, media))

    # First run reached the provider and acknowledged the ID, then the process was lost.
    transport = ManagedProviderTransport(
        provider="fal", operation="flux-dev.t2i",
        submit_fn=lambda fields: fal.fal_submit(client, "fal-ai/flux/dev", dict(fields), FAL_KEY)["request_id"],
        poll_fn=lambda call_id: fal.fal_poll(
            client, fal._fal_submission_for("fal-ai/flux/dev", call_id), FAL_KEY),
    )
    _reply, first = complete_step(bound.step, bound.journal, transport,
                                  outbound=dict(bound.step.approval.outbound),
                                  input_digests=bound.input_digests)
    assert first is True

    # The restart reattaches to the durable ID and imports exactly one asset.
    recovered = bind_environment({managed_service.MANAGED_STEP_ENV: json.dumps({
        "reference": bound.step.reference, **IDENTITY, "input_digests": dict(bound.input_digests),
    }, sort_keys=True)})
    assert recovered is not None
    result = fal.FalBackend(client=HttpClient(transport=_fal_transport(provider, media))).generate(
        entry, "t2i", dict(recovered.step.approval.outbound), tmp_path / "resumed", managed=recovered,
    )
    assert len([call for call in provider.calls if call["method"] == "POST"]) == 1
    assert len(result.image_paths) == 1 and result.image_paths[0].read_bytes() == media
    assert len(list((tmp_path / "resumed").glob("*.png"))) == 1


def test_confirmed_cancellation_is_recorded_and_stopping_the_wait_is_not(host_state):
    provider = Provider()
    bound = _bound(host_state, provider="fal", inputs={
        "execution": "cloud", "model": "flux-dev", "mode": "t2i", "prompt": "cancel", "seed": 2,
    })
    call_id = "flux-offline-call-1"
    # One admitted call exists, so a later stop or cancellation has something to fence.
    submitting = ManagedProviderTransport(provider="fal", operation="flux-dev.t2i",
                                          submit_fn=lambda _f: call_id, poll_fn=lambda _c: {})
    complete_step(bound.step, bound.journal, submitting,
                  outbound=dict(bound.step.approval.outbound), input_digests=bound.input_digests)

    # Stopping the wait leaves no durable stop: the provider call still exists and a poll may resume.
    stop_wait(submitting, call_id)
    assert [row[5] for row in _journal_rows(host_state, "attempts")] == [None]

    # A confirmed cancellation reserves the stop, confirms it with the provider, then fences replies.
    cancelled: list[str] = []
    transport = ManagedProviderTransport(
        provider="fal", operation="flux-dev.t2i",
        submit_fn=lambda _f: call_id, poll_fn=lambda _c: {},
        cancel_fn=cancelled.append,
    )
    confirm_cancel(bound.step, bound.journal, transport, call_id)
    assert cancelled == [call_id]
    assert _journal_rows(host_state, "attempts")[0][5] == call_id


def test_a_managed_request_without_a_known_price_or_with_a_reference_is_refused_before_transfer(host_state):
    # An operation the catalogue does not price is refused, not sent.
    with pytest.raises(ManagedServiceRefused):
        issue_for_request(inputs={"execution": "cloud", "model": "minimax-h3", "mode": "t2v",
                                  "prompt": "unpriced"},
                          identity=IDENTITY)
    # A local reference cannot be bound to an approval the host has not hashed.
    entry, _spec = ModelRegistry.load_default().get_by_mode("z-image", "i2i")
    with pytest.raises(ManagedServiceRefused):
        fal.declared_request(entry, "i2i", {"prompt": "x", "image_ref": "/tmp/reference.png"})
    assert not list((host_state / "machine-attempts").glob("*.step.json"))


def test_host_binds_routes_and_credentials_to_the_selected_backend_before_contact():
    """The host narrows the declared policy to one backend and withholds the sibling's key."""
    from astrid.core.execution import generic_host

    record = type("R", (), {"id": "generation.generate_audio"})()
    policy = {
        "allowed_destinations": ["queue.fal.run:443", "fal.run:443", "api.wavespeed.ai:443"],
        "allowed_protocols": ["dns", "tcp"],
    }
    fal_policy = generic_host._bind_routes_to_backend(record, policy, "cloud")
    assert fal_policy["allowed_destinations"] == ["queue.fal.run:443", "fal.run:443"]
    assert "api.wavespeed.ai:443" not in fal_policy["allowed_destinations"]
    assert "WAVESPEED_API_KEY" in generic_host._unbound_backend_credentials("cloud")
    assert "FAL_KEY" not in generic_host._unbound_backend_credentials("cloud")

    wavespeed_policy = generic_host._bind_routes_to_backend(record, policy, "wavespeed")
    assert wavespeed_policy["allowed_destinations"] == ["api.wavespeed.ai:443"]
    assert "FAL_KEY" in generic_host._unbound_backend_credentials("wavespeed")


def test_the_observable_broker_refuses_a_cross_provider_route_with_zero_contact():
    """A request the selected backend does not declare never reaches the provider."""
    from astrid.core.execution.network_broker import ObservableNetworkBroker

    broker = ObservableNetworkBroker(response_body=b"{}").register_admission(
        {"admission_digest": "a" * 64, "network_nonce": "nonce"},
        allowed_routes=["queue.fal.run:443"],
    )
    assert broker._route_allowed("https://queue.fal.run/fal-ai/flux/dev")
    # The sibling provider is not in the bound route set, so it is refused before any contact.
    assert not broker._route_allowed("https://api.wavespeed.ai/api/v3/minimax/music-3.0")
    assert not broker._route_allowed("https://rest.alpha.fal.ai/storage/auth/token")


def test_a_step_bound_to_another_attempt_is_refused(host_state):
    fragment = issue_for_request(inputs={"execution": "cloud", "model": "flux-dev", "mode": "t2i",
                                         "prompt": "bind", "seed": 3},
                                 identity=IDENTITY)
    payload = json.loads(fragment[managed_service.MANAGED_STEP_ENV])
    payload["attempt_id"] = "another-attempt"
    with pytest.raises(RemoteStepRefused):
        bind_environment({managed_service.MANAGED_STEP_ENV: json.dumps(payload)})
    assert not (host_state / "machine-attempts" / "attempts.sqlite3").exists()


def test_imported_asset_digest_matches_the_provider_bytes(host_state, tmp_path):
    media = b"\x89PNG\r\n\x1a\ndigest-checked-media"
    provider = Provider()
    entry, _spec = ModelRegistry.load_default().get_by_mode("flux-dev", "t2i")
    bound = _bound(host_state, provider="fal", inputs={
        "execution": "cloud", "model": "flux-dev", "mode": "t2i", "prompt": "digest", "seed": 9,
    })
    result = fal.FalBackend(client=HttpClient(transport=_fal_transport(provider, media))).generate(
        entry, "t2i", dict(bound.step.approval.outbound), tmp_path / "out", managed=bound,
    )
    published = result.image_paths[0]
    assert hashlib.sha256(published.read_bytes()).hexdigest() == hashlib.sha256(media).hexdigest()
    assert published.stat().st_size == len(media)

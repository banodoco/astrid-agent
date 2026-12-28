"""Plan 54 SP-42 — zero-double-generation fallback, pinned in one place.

The owner's ruling of 22 Dec 2026 (item 2, ``BLOCKING``) is the contract:

    automatic fallback may resubmit only with positive evidence that nothing was
    queued; on partial branch acceptance, a timeout or an ambiguous
    acknowledgement, reconcile the existing submission — never blindly retry.

The 2026-12-23 recon found no automatic resubmit anywhere in the tree, so the
rule already holds at every submit site. This module is the one place that pins
it, one case per site, so a later change cannot silently add a second job:

* the local ComfyUI fallback (``astrid/packs/vibecomfy/local_server_engine.py``):
  a partly accepted graph is stopped, a lost or ambiguous answer is never
  replaced, and one resubmit is allowed only for an outright refusal;
* the rented per-call fallback (``astrid/core/execution/machine_attempts.py``):
  a submit-path timeout and an ambiguous acknowledgement each reconcile the one
  admitted call, a refusal before the transport boundary stays the driver's own
  error, and only that positive nothing-queued evidence opens a fresh call;
* the ComfyUI client (``astrid/core/generation/backends/comfy_target.py``): one
  prompt per attempt, an unknown acceptance is flagged, an outright refusal is
  not treated as uncertain.

Every case is CPU-only and offline: the rented cases drive the real journal
through the repo's own steerable per-call double, and the rest use in-process
fakes. Deeper per-site coverage lives beside each site
(``tests/packs/vibecomfy/test_local_server_run.py``,
``tests/packs/runpod/test_sp5_fail_closed_reconciliation.py``,
``tests/core/generation/test_engine_endpoint_transport.py``); this file is the
single home that fails if any of them starts resubmitting.
"""

from __future__ import annotations

import urllib.error
from dataclasses import replace
from types import SimpleNamespace

import pytest

from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal
from astrid.core.execution.machine_run import MachineRunError, run_on_machine
from astrid.core.generation.backends.comfy_target import ComfyTarget, ComfyTargetClient
from astrid.core.generation.engine_contracts import TransportError
from astrid.packs.vibecomfy import local_server_engine
from tests.packs.runpod.test_sp5_fail_closed_reconciliation import (
    chain,  # noqa: F401 - reused double
)

PROMPT = {"prompt": {"1": {"class_type": "Example", "inputs": {}}}}


# ---------------------------------------------------------------------------
# The local ComfyUI fallback: reconcile the graph ComfyUI queued, never resubmit
# ---------------------------------------------------------------------------


class _RecordingComfyClient:
    """The scoped cancellation ``TargetRuntimeClient`` exposes when stopping a prompt."""

    def __init__(self) -> None:
        self.cancelled: list[str] = []

    def cancel_prompt(self, prompt_id: str) -> None:
        self.cancelled.append(prompt_id)


def _runtime_client(rejection, client=None):
    """The two attributes ``local_server_engine`` reads: the kept answer and its client."""
    return SimpleNamespace(rejection=rejection, client=client or _RecordingComfyClient())


def test_a_partly_accepted_graph_is_stopped_and_never_resubmitted():
    """ComfyUI queued the valid branches beside its refusal: stop them, do not resubmit."""
    runtime_client = _runtime_client({"prompt_id": "queued-1", "node_errors": {}})

    assert local_server_engine._accepted_prompt_id(runtime_client) == "queued-1"
    # A witnessed acceptance is an existing submission, not positive nothing-queued evidence.
    assert local_server_engine._refused_before_queueing(runtime_client) is False

    local_server_engine._stop_accepted_prompt(runtime_client)
    assert runtime_client.client.cancelled == ["queued-1"]

    # The loop's own resubmit gate stays shut: retries_left cannot spend a second job here.
    retries_left = 1
    assert not (retries_left and local_server_engine._refused_before_queueing(runtime_client))


@pytest.mark.parametrize("rejection", [None, "an answer that is not a refusal object"])
def test_a_lost_or_ambiguous_acceptance_is_never_resubmitted(rejection):
    """No witnessed answer: nothing to stop, and no positive evidence to resubmit on."""
    runtime_client = _runtime_client(rejection)

    assert local_server_engine._accepted_prompt_id(runtime_client) is None
    assert local_server_engine._refused_before_queueing(runtime_client) is False

    local_server_engine._stop_accepted_prompt(runtime_client)
    assert runtime_client.client.cancelled == []

    retries_left = 1
    assert not (retries_left and local_server_engine._refused_before_queueing(runtime_client))


def test_an_outright_refusal_is_the_only_positive_nothing_queued_evidence_for_one_resubmit():
    """An outright refusal carries no prompt id, so exactly one resubmit is safe."""
    rejection = {"error": {"type": "prompt_outputs_failed_validation",
                           "message": "Prompt outputs failed validation"}}
    runtime_client = _runtime_client(rejection)

    assert local_server_engine._accepted_prompt_id(runtime_client) is None
    assert local_server_engine._refused_before_queueing(runtime_client) is True

    # Nothing was queued, so stopping is a no-op.
    local_server_engine._stop_accepted_prompt(runtime_client)
    assert runtime_client.client.cancelled == []

    retries_left = 1
    assert retries_left and local_server_engine._refused_before_queueing(runtime_client)
    # One resubmit only: the flag is spent, so a second refusal is final.
    retries_left -= 1
    assert not (retries_left and local_server_engine._refused_before_queueing(runtime_client))


# ---------------------------------------------------------------------------
# The rented per-call fallback: one transport per admitted attempt
# ---------------------------------------------------------------------------


def _events(chain) -> list[str]:
    return [event for event, _ in chain.events]


def test_a_submit_path_timeout_reconciles_the_one_call_and_issues_no_second_job(chain):
    """The call may exist; a timeout reconciles it through the authenticated lookup."""
    chain.plan["submit_error"] = TimeoutError("the provider call timed out after it was entered")

    fetched = chain.run()

    assert _events(chain).count("transport") == 1
    assert _events(chain).count("recover") == 1
    assert sorted(fetched["files"]) == ["clip.mp4", "manifest.json"]


def test_an_ambiguous_acknowledgement_reports_unknown_and_a_retry_reconciles_without_a_second_job(chain):
    """No authenticated recovery: report uncertainty. A retry reconciles, never resubmits."""
    chain.plan["submit_error"] = RuntimeError("the acceptance reply was lost")
    chain.plan["recover_error"] = RuntimeError("the provider lookup did not answer")

    with pytest.raises(MachineRunError) as refusal:
        chain.run()
    assert "Do not resubmit" in str(refusal.value)

    # The caller re-enters the same admitted attempt; it may not reach the provider again.
    with pytest.raises(MachineRunError):
        chain.run()
    assert _events(chain).count("transport") == 1
    assert not any(event == "fetch" for event, _ in chain.events)


def test_a_refusal_before_the_transport_boundary_is_the_drivers_own_error(chain):
    """A refusal that never reached transport is not a possible call to reconcile."""

    class _RefusedBeforeTransport(Exception):
        pass

    chain.plan["refuse"] = _RefusedBeforeTransport("the provider was never entered")

    with pytest.raises(_RefusedBeforeTransport):
        chain.run()

    assert _events(chain).count("transport") == 0
    assert _events(chain).count("recover") == 0


def test_only_nothing_queued_evidence_opens_a_fresh_admitted_call(chain):
    """After a pre-transport refusal, a distinct admitted call may submit exactly once."""
    chain.plan["refuse"] = RuntimeError("the provider was never entered")
    with pytest.raises(RuntimeError):
        chain.run()
    assert _events(chain).count("transport") == 0

    # Positive nothing-queued evidence: a fresh attempt identity is free to reach the provider.
    chain.plan["refuse"] = None
    fresh = replace(chain.attempt, attempt_id="b")
    fresh_job = replace(chain.job, attempt_id="b", attempt=fresh)
    owner = chain.entry.binding(pack_roots=(), holds=None, credentials=lambda name: None, environ={})
    journal = SQLiteMachineAttemptJournal(fresh, excluded_roots=(chain.job.scratch,))

    fetched = run_on_machine(chain.entry.for_host(owner, attempt=fresh), fresh_job,
                             destination=chain.output, cancelled=lambda: False,
                             journal=journal, poll_seconds=0.01, sleep=lambda seconds: None)

    assert _events(chain).count("transport") == 1
    assert sorted(fetched["files"]) == ["clip.mp4", "manifest.json"]


# ---------------------------------------------------------------------------
# The ComfyUI client: one prompt per attempt, an unknown answer is flagged
# ---------------------------------------------------------------------------


def _client(monkeypatch, handler):
    """A real client whose one wire call is steered in process; no socket is opened."""
    client = ComfyTargetClient(ComfyTarget("http://127.0.0.1:8188", "attached"))
    calls: list[str] = []

    def fake_json(path, payload=None, **kwargs):
        calls.append(path)
        return handler(path, payload)

    monkeypatch.setattr(client, "_json", fake_json)
    return client, calls


def test_a_client_submits_at_most_one_prompt_and_the_second_is_refused_for_reconciliation(monkeypatch):
    client, calls = _client(monkeypatch, lambda path, payload: {"prompt_id": "prompt-1"})

    assert client.submit_prompt(PROMPT)["prompt_id"] == "prompt-1"
    with pytest.raises(TransportError, match="do not resubmit; reconcile the original attempt"):
        client.submit_prompt(PROMPT)
    assert calls == ["/prompt"]


def test_an_unknown_acceptance_is_flagged_and_never_replayed(monkeypatch):
    def lost(path, payload):
        raise OSError("the acceptance reply was lost")

    client, calls = _client(monkeypatch, lost)

    with pytest.raises(TransportError) as refusal:
        client.submit_prompt(PROMPT)
    assert getattr(refusal.value, "acceptance_known", None) is False
    assert "do not resubmit; reconcile the original attempt" in str(refusal.value)
    assert calls == ["/prompt"]


@pytest.mark.parametrize("code", [400, 401, 403, 404, 422])
def test_an_outright_refusal_is_not_an_unknown_acceptance(code, monkeypatch):
    def refused(path, payload):
        raise urllib.error.HTTPError(path, code, "refused", {}, None)

    client, calls = _client(monkeypatch, refused)

    with pytest.raises(urllib.error.HTTPError) as refusal:
        client.submit_prompt(PROMPT)
    assert refusal.value.code == code
    # A refusal is not an acceptance; it carries no ``acceptance_known`` uncertainty.
    assert getattr(refusal.value, "acceptance_known", "absent") == "absent"
    assert calls == ["/prompt"]

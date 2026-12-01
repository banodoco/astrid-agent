"""TR-1 isolated fake-service fixtures; not proof of P35 HTTP or durable restore."""
from dataclasses import replace

import pytest

from astrid.core.generation.requirements_grants import (
    CurrentGrantStatus,
    GrantConsumer,
    GrantRefused,
    model_grant_key,
    pack_grant_key,
)

NODE = {"repo": "https://github.com/example/SAM", "commit": "a" * 40,
        "requirements_txt": "requirements.txt", "pip_no_deps": ["a==1", "b==2"]}
MODEL = {"source": "https://example.org/model.safetensors",
         "destination": "checkpoints/model.safetensors", "sha256": "b" * 64}


class FakeLedger:
    """Actor-bound fake of the proposed live client, not a restore implementation."""

    def __init__(self, actor="owner"):
        self.actor = actor
        self.records = {}
        self.reads = []
        self.available = True
        self.restore_reconciled = True
        self.reply_override = None

    def current_status(self, key):
        self.reads.append((self.actor, key))
        if not self.available:
            raise OSError("fake unavailable")
        if self.reply_override is not None:
            return self.reply_override
        state, generation = self.records.get((self.actor, key), ("absent", 0))
        return CurrentGrantStatus(self.actor, key.grant_id, state, state == "approved",
                                  generation, self.restore_reconciled)

    def approve(self, key):
        old = self.records.get((self.actor, key))
        if old is not None and old[0] == "revoked":
            raise ValueError("explicit reapproval required")
        self.records[(self.actor, key)] = old or ("approved", 1)
        return self.current_status(key)

    def revoke(self, key):
        _, generation = self.records[(self.actor, key)]
        self.records[(self.actor, key)] = ("revoked", generation)

    def reapprove(self, key):
        state, generation = self.records[(self.actor, key)]
        assert state == "revoked"
        self.records[(self.actor, key)] = ("approved", generation + 1)


@pytest.fixture
def scenario():
    ledger = FakeLedger()
    key = pack_grant_key(NODE, placement_class="attached")
    consumer = GrantConsumer(actor_id="owner", reader=ledger)
    return ledger, key, consumer


def test_second_workflow_authorized_but_missing_dependencies_not_ready(scenario):
    ledger, key, consumer = scenario
    ledger.approve(key)
    first = consumer.assess_plan(key, target_ready=True, target_issues=())
    second = consumer.assess_plan(key, target_ready=False,
                                  target_issues=("missing_dependency",))
    assert first.grant == second.grant
    assert second.grant.authorized
    assert second.grant.generation == 1
    assert not second.target_ready
    assert second.target_issues == ("missing_dependency",)
    for issue in ("target_unavailable", "compute_failed"):
        result = consumer.assess_plan(key, target_ready=False, target_issues=(issue,))
        assert result.grant.authorized and not result.target_ready
        assert result.target_issues == (issue,)


def test_pack_identity_uses_p56_and_changed_source_commit_recipe_class_refused(scenario):
    from vibecomfy.node_approvals import approval_record

    ledger, key, consumer = scenario
    expected = approval_record(NODE, placement_class="attached")
    assert key.subject == expected["identity"]["repo"]
    assert key.digest == expected["approval_sha256"]
    ledger.approve(key)
    planned = consumer.observe(key)
    variants = [
        pack_grant_key({**NODE, "repo": "https://github.com/example/Other"}, placement_class="attached"),
        pack_grant_key({**NODE, "commit": "c" * 40}, placement_class="attached"),
        pack_grant_key({**NODE, "requirements_txt": "other.txt"}, placement_class="attached"),
        pack_grant_key({**NODE, "pip_no_deps": ["b==2", "a==1"]}, placement_class="attached"),
        pack_grant_key(NODE, placement_class="local"),
    ]
    for changed in variants:
        assert changed != key
        assert not consumer.observe(changed).authorized
        with pytest.raises(GrantRefused):
            consumer.require_current_grant(planned, changed)
    consumer.require_current_grant(planned, key)


def test_model_source_destination_hash_bind_exact_identity():
    ledger = FakeLedger()
    consumer = GrantConsumer(actor_id="owner", reader=ledger)
    key = model_grant_key(**MODEL)
    ledger.approve(key)
    planned = consumer.observe(key)
    for field, value in (("source", "https://example.org/other.safetensors"),
                         ("destination", "vae/model.safetensors"),
                         ("sha256", "d" * 64)):
        changed = model_grant_key(**{**MODEL, field: value})
        assert changed != key
        assert not consumer.observe(changed).authorized
        with pytest.raises(GrantRefused):
            consumer.require_current_grant(planned, changed)
    consumer.require_current_grant(planned, key)


@pytest.mark.parametrize("changes", [
    {"sha256": None}, {"sha256": "unknown"}, {"destination": "../escape"},
    {"destination": "checkpoints//model"}, {"destination": "/absolute"},
    {"source": "https://user:password@example.org/model"},
    {"source": "https://example.org/model?token=secret"},
])
def test_model_unadmitted_identity_refused(changes):
    with pytest.raises(ValueError):
        model_grant_key(**{**MODEL, **changes})


def test_other_actor_and_misbound_client_refuse_even_same_grant_id(scenario):
    ledger, key, consumer = scenario
    ledger.approve(key)
    planned = consumer.observe(key)
    ledger.actor = "other"
    other = GrantConsumer(actor_id="other", reader=ledger)
    assert other.observe(key).state == "absent"
    ledger.approve(key)
    assert other.observe(key).grant_id == planned.grant_id
    assert other.observe(key).authorized
    with pytest.raises(GrantRefused):
        other.require_current_grant(planned, key)
    assert consumer.observe(key).state == "unavailable"
    with pytest.raises(GrantRefused):
        consumer.require_current_grant(planned, key)


def test_unavailable_fails_closed_even_for_old_independent_consent(scenario):
    ledger, key, consumer = scenario
    absent = consumer.observe(key)
    assert absent.state == "absent" and not absent.authorized
    assert not absent.blocks_new_writes  # separate P56 gate still required
    assert consumer.recheck_before_write(absent, key) == absent
    with pytest.raises(GrantRefused):
        consumer.require_current_grant(absent, key)
    ledger.available = False
    blocked = consumer.observe(key)
    assert blocked.state == "unavailable" and blocked.blocks_new_writes
    with pytest.raises(GrantRefused):
        consumer.recheck_before_write(absent, key)
    ledger.available = True
    ledger.approve(key)
    approved = consumer.observe(key)
    ledger.available = False
    with pytest.raises(GrantRefused):
        consumer.require_current_grant(approved, key)


@pytest.mark.parametrize("changes", [
    {"actor_id": "other"}, {"grant_id": "pack-wrong"},
    {"state": "approved", "authorized": False}, {"state": "absent", "generation": 1},
    {"generation": True}, {"generation": 0}, {"generation": -1},
    {"restore_reconciled": False}, {"restore_reconciled": 1},
])
def test_invalid_status_refuses(scenario, changes):
    ledger, key, consumer = scenario
    valid = ledger.approve(key)
    planned = consumer.observe(key)
    ledger.reply_override = replace(valid, **changes)
    assert consumer.observe(key).state == "unavailable"
    with pytest.raises(GrantRefused):
        consumer.require_current_grant(planned, key)


def test_recheck_each_new_write_revocation_and_stale_receipt(scenario):
    ledger, key, consumer = scenario
    absent = consumer.observe(key)
    old_receipt = ledger.approve(key)
    planned = consumer.observe(key)
    writes = []

    def next_write(action):
        consumer.require_current_grant(planned, key)
        writes.append(action)

    reads = len(ledger.reads)
    next_write("first")
    ledger.revoke(key)
    # Historical command receipt remains approved; it is not queried or used.
    assert old_receipt.authorized
    with pytest.raises(GrantRefused):
        next_write("second")
    assert len(ledger.reads) == reads + 2
    assert writes == ["first"]
    assert consumer.observe(key).state == "revoked"
    with pytest.raises(GrantRefused):
        consumer.recheck_before_write(absent, key)
    with pytest.raises(ValueError, match="explicit reapproval"):
        ledger.approve(key)


def test_restore_old_backup_denied_until_replay_and_after_revoke(scenario):
    ledger, key, consumer = scenario
    ledger.approve(key)
    planned = consumer.observe(key)
    old_backup = dict(ledger.records)
    ledger.revoke(key)
    tombstones = dict(ledger.records)
    # Fake P35 boundary: old approved backup is visible only with the barrier
    # closed; replay restores the authoritative tombstone before reopening.
    ledger.restore_reconciled = False
    ledger.records = old_backup
    assert consumer.observe(key).state == "unavailable"
    with pytest.raises(GrantRefused):
        consumer.require_current_grant(planned, key)
    ledger.records = tombstones
    ledger.restore_reconciled = True
    assert consumer.observe(key).state == "revoked"
    with pytest.raises(GrantRefused):
        consumer.require_current_grant(planned, key)


def test_explicit_regrant_allows_new_plan_only(scenario):
    ledger, key, consumer = scenario
    ledger.approve(key)
    original = consumer.observe(key)
    ledger.revoke(key)
    revoked = consumer.observe(key)
    ledger.reapprove(key)
    fresh = consumer.observe(key)
    assert fresh.authorized and fresh.generation == original.generation + 1
    for old in (original, revoked):
        with pytest.raises(GrantRefused):
            consumer.require_current_grant(old, key)
    consumer.require_current_grant(fresh, key)
    # Later revocation blocks even a replay of the newer historical approval.
    receipt = ledger.current_status(key)
    ledger.revoke(key)
    assert receipt.authorized and not consumer.observe(key).authorized
    with pytest.raises(GrantRefused):
        consumer.require_current_grant(fresh, key)

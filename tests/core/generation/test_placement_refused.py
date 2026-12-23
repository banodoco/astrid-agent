"""Shared placement refusals and provider extension boundaries."""
import json

import pytest

from astrid.core.generation import engine_contracts as contracts
from astrid.core.generation.engine_contracts import PlacementDescriptor, PlacementRefused, next_delay


def test_refusal_requires_gate():
    with pytest.raises(TypeError):
        PlacementRefused("unconfirmed")


def test_delay_respects_provider_minimum_and_exponential_cap(monkeypatch):
    monkeypatch.setattr(contracts.random, "uniform", lambda *args: 0)
    assert [next_delay(n, None) for n in range(1, 8)] == [5, 10, 20, 40, 60, 60, 60]
    assert next_delay(1, 12) == 12
    assert next_delay(1000000, 90) == 90
    assert next_delay(1000000, 1) == 60


def test_delay_adds_bounded_jitter(monkeypatch):
    monkeypatch.setattr(contracts.random, "uniform", lambda *args: 0.25)
    assert next_delay(1, 12) == 12.25


@pytest.mark.parametrize("kind", ["local", "runpod"])
def test_builtin_engine_placement_is_accepted(kind):
    assert PlacementDescriptor("astrid.generation-placement.v1", (kind,), kind, None, False).default == kind


def test_unregistered_engine_placement_is_refused():
    with pytest.raises(ValueError, match="invalid placement"):
        PlacementDescriptor("astrid.generation-placement.v1", ("unregistered",), "unregistered", None, False)


def test_registered_provider_needs_no_core_change(monkeypatch):
    from astrid.core.generation import placement
    monkeypatch.setattr(placement, "registered_machine_kinds", lambda: ("second-provider",))
    assert PlacementDescriptor("astrid.generation-placement.v1", ("second-provider",),
                               "second-provider", None, False).default == "second-provider"


class OfflineApprover:
    """Only this test double issues approvals, independently of SDK request data."""

    def __init__(self, tmp_path, monkeypatch, *, account_id="account"):
        from astrid.core.generation import placement

        self.now = 10_000
        self.account_id = account_id
        self.directory = tmp_path / "host-state" / "machine-attempts"
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(self.directory.parent))
        monkeypatch.setattr(placement, "time", lambda: self.now)

    def write(self, name, body):
        path = self.directory / name
        path.write_text(json.dumps(body))
        path.chmod(0o600)
        return path

    def issue(self, *, omit=None, **changes):
        from astrid.core.foundation.hash import canonical_json_digest

        record = dict(account_id=self.account_id, project_id="project", provider_binding="a" * 64,
                      request_sha256="b" * 64, expires_at=10_060, max_usd_micros=100,
                      compute_usd_micros=70, setup_usd_micros=10, storage_usd_micros=10, transfer_usd_micros=10)
        record.update(changes)
        if omit:
            del record[omit]
        reference = canonical_json_digest(record)
        self.write(f"{record['provider_binding']}.account.json", {"account_id": self.account_id})
        self.write(f"{reference}.approval.json", record)
        return reference


@pytest.mark.parametrize("changes", [
    {"omit": "setup_usd_micros"}, {"omit": "storage_usd_micros"}, {"omit": "transfer_usd_micros"},
    {"compute_usd_micros": None}, {"compute_usd_micros": -1}, {"transfer_usd_micros": False},
    {"max_usd_micros": 99}, {"max_usd_micros": True}, {"expires_at": 10_000},
    {"expires_at": float("inf")}, {"account_id": "other"},
])
def test_paid_bound_requires_every_cost_and_a_current_account(tmp_path, monkeypatch, changes):
    from astrid.core.generation.placement import PaidCallApproval

    host = OfflineApprover(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="paid execution"):
        PaidCallApproval.read(host.issue(**changes))


def test_paid_approval_is_an_expiring_private_content_address(tmp_path, monkeypatch):
    from astrid.core.generation.placement import PaidCallApproval

    host = OfflineApprover(tmp_path, monkeypatch)
    ref = host.issue()
    assert PaidCallApproval.read(ref).max_usd_micros == 100
    path = host.directory / f"{ref}.approval.json"
    original = json.loads(path.read_text())
    for forged in (original, str(path), "f" * 64):
        with pytest.raises(ValueError, match="approved paid execution"):
            PaidCallApproval.read(forged)
    path.chmod(0o644)
    with pytest.raises(ValueError, match="approved paid execution"):
        PaidCallApproval.read(ref)
    host.write(path.name, {**original, "max_usd_micros": 101})
    with pytest.raises(ValueError, match="approved paid execution"):
        PaidCallApproval.read(ref)
    host.issue()
    host.now += 60
    with pytest.raises(ValueError, match="expired"):
        PaidCallApproval.read(ref)

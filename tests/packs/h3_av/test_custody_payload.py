"""Serialization definition only; lifecycle authentication remains unimplemented."""
import copy

import pytest

from astrid.packs.h3_av.shared.custody_payload import canonical_bytes, payload_digest


@pytest.fixture
def payload():
    return {
        "version": 1, "public_request": {"prompt": "Change left half"},
        "request_relationship": {"original": "request-a", "prepared": "request-b"},
        "resolved_job": {"digest": "job-a"}, "contribution_snapshot": {"digest": "snapshot-a"},
        "compilation": {"digest": "compilation-a"},
        "workflow_members": {"workflow.py": {"sha256": "member-a"}},
        "workflow_inputs": {"source_video": {"sha256": "source-a"}},
        "permission_assets": [{"sha256": "mask-a", "grant": "g1", "occurrence": "o1", "selector": 0}],
        "mask_schedule": {"permissions": ["g1"]}, "reference_identities": [],
        "resource_estimate": {"raw_rgb_bytes": 294912},
    }


def test_canonical_document_is_key_order_independent_and_utf8(payload):
    reversed_keys = dict(reversed(list(payload.items())))
    assert canonical_bytes(payload) == canonical_bytes(reversed_keys)
    payload["public_request"]["prompt"] = "é"
    assert b"\xc3\xa9" in canonical_bytes(payload)


@pytest.mark.parametrize("section", [
    "public_request", "request_relationship", "resolved_job", "contribution_snapshot",
    "compilation", "workflow_members", "workflow_inputs", "mask_schedule", "resource_estimate",
])
def test_every_semantic_section_affects_commitment(payload, section):
    changed = copy.deepcopy(payload)
    changed[section]["changed"] = True
    assert payload_digest(changed) != payload_digest(payload)


@pytest.mark.parametrize("field", ["sha256", "grant", "occurrence", "selector"])
def test_permission_bytes_and_associations_affect_commitment(payload, field):
    changed = copy.deepcopy(payload)
    changed["permission_assets"][0][field] = "substituted"
    assert payload_digest(changed) != payload_digest(payload)


@pytest.mark.parametrize("change", ["missing", "extra", "locator", "bound_file", "nan"])
def test_incomplete_or_unprojected_document_is_rejected(payload, change):
    if change == "missing":
        del payload["mask_schedule"]
    elif change == "extra":
        payload["worker_digest"] = "self-consistent"
    elif change == "locator":
        payload["permission_assets"][0]["path"] = "/worker/mask.png"
    elif change == "bound_file":
        payload["resolved_job"]["bound_file"] = "/worker/look.png"
    else:
        payload["resource_estimate"]["bytes"] = float("nan")
    with pytest.raises(ValueError):
        canonical_bytes(payload)


def test_a_projected_bound_file_identity_is_accepted(payload):
    """A conditioned file is bound by admitted content identity, not by a locator."""
    payload["resolved_job"]["bound_file"] = {"asset": "image_ref", "sha256": "a" * 64, "size": 3042}
    assert b"image_ref" in canonical_bytes(payload)
    payload["resolved_job"]["bound_file"]["size"] = "3042"
    with pytest.raises(ValueError):
        canonical_bytes(payload)

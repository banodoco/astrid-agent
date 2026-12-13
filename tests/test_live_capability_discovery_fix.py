"""Focused regressions for the live capability-discovery UX wave."""

from __future__ import annotations

import pytest

import astrid


def test_lookup_errors_offer_bounded_id_and_kind_recovery() -> None:
    with pytest.raises(astrid.CapabilityNotFoundError, match="nearest matches:.*generation.generate_image"):
        astrid.get_capability(
            "generation.generate_imge",
            kind="executor",
        )

    with pytest.raises(astrid.CapabilityNotFoundError, match="registered as executor; retry with kind='executor'"):
        astrid.get_capability(
            "generation.generate_image",
            kind="orchestrator",
        )

    with pytest.raises(astrid.CapabilityNotFoundError) as far:
        astrid.get_capability(
            "far.unknown.capability.edge.zzzz",
            kind="executor",
        )
    far_message = str(far.value)
    assert "no close catalog match" in far_message
    assert "discover()" in far_message
    assert "nearest matches" not in far_message

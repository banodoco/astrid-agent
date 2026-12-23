"""Focused regressions for the live capability-discovery UX wave."""

from __future__ import annotations

import pytest

import astrid

# D10: the executors below moved to poms_packs
# (config/astrid-beta-capabilities.json, "Moved to poms_packs") and are tested
# in their own repository. The live capability API must refuse them instead of
# resolving a stale catalog entry.
MOVED_EXECUTOR_IDS = (
    "understanding.audio_understand",
    "understanding.understand",
    "editorial.transcribe",
    "video_editing.hype",
)


def test_moved_executors_are_not_discoverable() -> None:
    for executor_id in MOVED_EXECUTOR_IDS:
        with pytest.raises(astrid.CapabilityNotFoundError) as raised:
            astrid.get_capability(executor_id, kind="executor")
        assert executor_id in str(raised.value)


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

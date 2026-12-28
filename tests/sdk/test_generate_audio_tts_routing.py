from __future__ import annotations

from types import SimpleNamespace

import pytest

from astrid.sdk import generation
from astrid.sdk.exceptions import CapabilityValidationError


def _generation_client(generation_id: str = "generation-1", variant_id: str = "variant-1"):
    """A minimal Runtime-shaped client resolving one generation's one variant."""
    row = {"variant_id": variant_id, "generation_id": generation_id,
           "object_id": "sha256:" + "a" * 64}
    return SimpleNamespace(
        generations=SimpleNamespace(
            show=lambda project, gid: SimpleNamespace(
                ok=True, data={"generation_id": gid, "project_id": project, "version": 1}),
            variants=lambda project, gid: SimpleNamespace(ok=True, data=[[row], None]),
        ),
    )


def test_tts_inputs_map_prompt_alias_to_speech():
    assert generation._speech_inputs_from_audio_request({
        "prompt": "Exact words.",
        "voice": "en-GB-RyanNeural",
        "rate": "+5%",
        "provider": "edge-tts",
    }) == {
        "text": "Exact words.",
        "voice": "en-GB-RyanNeural",
        "rate": "+5%",
        "provider": "edge-tts",
    }


def test_tts_rejects_music_only_inputs():
    with pytest.raises(CapabilityValidationError, match="unsupported input"):
        generation._speech_inputs_from_audio_request({"text": "Hi.", "count": 2})


def test_tts_rejects_conflicting_text_and_prompt():
    with pytest.raises(CapabilityValidationError, match="conflicting"):
        generation._speech_inputs_from_audio_request({"text": "A.", "prompt": "B."})


def test_typed_audio_facade_routes_tts_without_music_registry(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_invoke(self, capability_id, **kwargs):
        calls.append((capability_id, kwargs))
        return {"ok": True}

    monkeypatch.setattr(generation.GenerationFacade, "_invoke", fake_invoke)
    monkeypatch.setattr(
        generation,
        "_resolve_invoke_project",
        lambda **kwargs: (None, "demo"),
    )
    monkeypatch.setattr(generation, "_reconstruct_generation_result", lambda value: value)

    result = generation.GenerationFacade().audio(
        model="ignored-for-tts",
        mode="tts",
        prompt="The exact authored words.",
        project="demo",
    )

    assert result == {"ok": True}
    assert calls[0][0] == "generation.generate_speech"
    assert calls[0][1]["inputs"] == {"text": "The exact authored words."}


def test_tts_refuses_a_destination_by_name(monkeypatch):
    """R2.1 — ``mode='tts'`` has no lineage or placement, so a destination is refused.

    The destination is resolved (read-only) and then refused by name; nothing is
    invoked, so the caller's intent is never silently dropped.
    """
    calls: list[tuple[str, dict]] = []

    def fake_invoke(self, capability_id, **kwargs):
        calls.append((capability_id, kwargs))
        return {"ok": True}

    monkeypatch.setattr(generation.GenerationFacade, "_invoke", fake_invoke)
    monkeypatch.setattr(generation, "_resolve_invoke_project", lambda **kwargs: (None, "demo"))

    with pytest.raises(CapabilityValidationError) as refused:
        generation.GenerationFacade().audio(
            model="ignored-for-tts",
            mode="tts",
            prompt="The exact authored words.",
            project="demo",
            client=_generation_client(),
            destination={"variant_of": {"generation_id": "generation-1",
                                        "variant_id": "variant-1"}},
        )

    assert refused.value.details.get("code") == "destination_unsupported_for_mode"
    assert "mode='tts'" in str(refused.value)
    assert calls == []

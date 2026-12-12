"""Tests for URL extraction from WaveSpeedAI prediction result shapes."""

from __future__ import annotations

import hashlib
import json

from astrid.core.generation.backends import wavespeed
from astrid.core.generation.backends.wavespeed import _extract_asset_urls
from astrid.core.model_catalog.registry import ModelRegistry
from astrid.core.util.http import HttpClient


class TestExtractWavespeedUrls:
    """Real-world shapes for WavespeedBackend._extract_asset_urls.

    WaveSpeed's completed prediction ``data`` carries ``outputs`` as a list
    of plain URL strings (observed live: music-3.0 returned
    ``["https://.../1.mp3"]``).  Dict-shaped outputs are handled too.
    """

    def test_outputs_list_of_strings(self) -> None:
        result = {
            "outputs": [
                "https://d1q70pf5vjeyhc.cloudfront.net/predictions/abc/1.mp3",
            ],
            "status": "completed",
        }
        assert _extract_asset_urls(result) == [
            "https://d1q70pf5vjeyhc.cloudfront.net/predictions/abc/1.mp3",
        ]

    def test_outputs_list_of_audio_dicts(self) -> None:
        result = {
            "outputs": [
                {"audio": {"url": "https://cdn.wavespeed.ai/1.mp3"}},
                {"audio": {"url": "https://cdn.wavespeed.ai/2.wav"}},
            ]
        }
        assert _extract_asset_urls(result) == [
            "https://cdn.wavespeed.ai/1.mp3",
            "https://cdn.wavespeed.ai/2.wav",
        ]

    def test_outputs_list_of_plain_dict_urls(self) -> None:
        result = {"outputs": [{"url": "https://cdn.wavespeed.ai/1.mp3"}]}
        assert _extract_asset_urls(result) == ["https://cdn.wavespeed.ai/1.mp3"]

    def test_outputs_dict_with_audio(self) -> None:
        result = {"outputs": {"audio": {"url": "https://cdn.wavespeed.ai/1.mp3"}}}
        assert _extract_asset_urls(result) == ["https://cdn.wavespeed.ai/1.mp3"]

    def test_single_audio_object(self) -> None:
        result = {"audio": {"url": "https://cdn.wavespeed.ai/1.mp3"}}
        assert _extract_asset_urls(result) == ["https://cdn.wavespeed.ai/1.mp3"]

    def test_output_direct_url(self) -> None:
        result = {"output": "https://cdn.wavespeed.ai/1.mp3"}
        assert _extract_asset_urls(result) == ["https://cdn.wavespeed.ai/1.mp3"]

    def test_output_object_url(self) -> None:
        result = {"output": {"url": "https://cdn.wavespeed.ai/1.mp3"}}
        assert _extract_asset_urls(result) == ["https://cdn.wavespeed.ai/1.mp3"]

    def test_url_key_fallback(self) -> None:
        result = {"audio_url": "https://cdn.wavespeed.ai/1.mp3"}
        assert _extract_asset_urls(result) == ["https://cdn.wavespeed.ai/1.mp3"]

    def test_empty_result_returns_empty_list(self) -> None:
        assert _extract_asset_urls({}) == []

    def test_mixed_string_and_dict_outputs(self) -> None:
        result = {
            "outputs": [
                "https://cdn.wavespeed.ai/1.mp3",
                {"audio": {"url": "https://cdn.wavespeed.ai/2.wav"}},
            ]
        }
        assert _extract_asset_urls(result) == [
            "https://cdn.wavespeed.ai/1.mp3",
            "https://cdn.wavespeed.ai/2.wav",
        ]


def test_minimax_music_30_offline_submit_poll_and_media_digest(tmp_path, monkeypatch):
    """Real catalogue + WavespeedBackend.generate + wavespeed_submit_and_poll.

    HTTP is intercepted at the HttpClient transport seam: every request must
    match an expected submit, poll, or synthetic-media URL, and anything
    else raises. Only the dummy credential below is ever presented.
    """
    dummy_key = "dummy-wavespeed-key-offline-fixture"
    monkeypatch.setattr(
        wavespeed, "load_provider_key", lambda provider, env_file=None: dummy_key
    )
    entry, mode_spec = ModelRegistry.load_default().get_by_mode(
        "minimax-music-3.0", "music"
    )
    submit_url = "https://api.wavespeed.ai/api/v3/minimax/music-3.0"
    assert mode_spec.backends["wavespeed"].endpoint == submit_url

    prediction_id = "minimax-music-30-offline-prediction-1"
    result_url = (
        f"https://api.wavespeed.ai/api/v3/predictions/{prediction_id}/result"
    )
    media_url = "https://cdn.example/minimax-music-30-offline.mp3"
    media_bytes = b"ID3\x03\x00synthetic-minimax-music-30-offline-audio"
    calls: list[dict] = []

    def transport(request):
        calls.append({
            "method": request.method,
            "url": request.full_url,
            "authorization": request.get_header("Authorization"),
            "body": json.loads(request.data.decode("utf-8")) if request.data else None,
        })
        if request.method == "POST" and request.full_url == submit_url:
            return 200, json.dumps({"data": {
                "id": prediction_id,
                "status": "created",
                "urls": {"get": result_url},
            }}).encode("utf-8")
        if request.method == "GET" and request.full_url == result_url:
            return 200, json.dumps({"data": {
                "id": prediction_id,
                "status": "completed",
                "outputs": [media_url],
            }}).encode("utf-8")
        if request.method == "GET" and request.full_url == media_url:
            return 200, media_bytes
        raise AssertionError(
            f"unexpected offline request: {request.method} {request.full_url}"
        )

    offline_client = HttpClient(transport=transport)
    result = wavespeed.WavespeedBackend(client=offline_client).generate(
        entry, "music", {
            "prompt": "upbeat synth-pop chorus",
            "lyrics_prompt": "[verse] softly the world begins to breathe",
            "instrumental": False,
        }, tmp_path / "out",
    )

    submits = [call for call in calls if call["method"] == "POST"]
    assert len(submits) == 1
    assert submits[0]["url"] == submit_url
    assert submits[0]["authorization"] == f"Bearer {dummy_key}"
    assert submits[0]["body"] == {
        "prompt": "upbeat synth-pop chorus",
        "lyrics": "[verse] softly the world begins to breathe",
        "is_instrumental": False,
    }
    assert submits[0]["body"]["is_instrumental"] is False
    polls = [call for call in calls if call["method"] == "GET" and prediction_id in call["url"]]
    assert [call["url"] for call in polls] == [result_url]
    assert result.request_id == prediction_id
    assert result.model_actual == submit_url
    assert result.source_urls == [media_url]
    assert len(result.image_paths) == 1
    assert hashlib.sha256(result.image_paths[0].read_bytes()).hexdigest() == (
        hashlib.sha256(media_bytes).hexdigest()
    )

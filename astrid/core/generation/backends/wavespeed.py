"""WavespeedBackend — cloud generation via the WaveSpeedAI HTTP API.

Mirrors the fal adapter: all HTTP transport goes through
:class:`~astrid.core.util.http.HttpClient` and jobs are submitted/polled via
:func:`~astrid.core.util.http.wavespeed_submit_and_poll`.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from astrid.core.generation.backends.base import (
    BackendAdapter,
    GenerationResult,
    split_feature_support,
)
from astrid.core.model_catalog.schema import BackendSpec, ModelEntry
from astrid.core.util.generation_helpers import (
    DEFAULT_OUTPUT_MAX_BYTES,
    download_output,
    load_provider_key,
    output_suffix,
)
from astrid.core.util.http import (
    WAVESPEED_API_URL,
    HttpClient,
    default_client,
    wavespeed_poll,
    wavespeed_submit,
    wavespeed_submit_and_poll,
)

logger = logging.getLogger(__name__)


#: Reference parameters whose bytes the host cannot bind before a managed step.
_REFERENCE_PARAMS = frozenset({
    "image_ref", "image_refs", "mask_ref", "image_end_ref", "video_ref", "video_refs",
    "audio_ref", "audio_refs",
})


def declared_request(entry: ModelEntry, mode: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Return the endpoint and the exact provider payload for one reference-free WaveSpeed request.

    A managed step binds this payload to its approval, so the host and the action
    compute it the same way. A request that names a local reference is refused:
    the approval cannot bind bytes the host has not seen.
    """
    from astrid.core.execution.managed_service import ManagedServiceRefused

    try:
        backend_spec: BackendSpec = entry.modes[mode].backends["wavespeed"]
    except KeyError as exc:
        raise ValueError(
            f"model {getattr(entry, 'id', '?')!r} mode {mode!r} has no wavespeed backend"
        ) from exc
    param_map: dict[str, str] = dict(backend_spec.param_map)
    if not param_map:
        param_map = dict(WavespeedBackend.DEFAULT_PARAM_MAP.get(mode, {}))
    payload: dict[str, Any] = {}
    for canon, remote_param in param_map.items():
        if canon == "count":
            continue
        if canon not in params or params[canon] is None:
            continue
        if canon in _REFERENCE_PARAMS:
            raise ManagedServiceRefused(
                f"managed wavespeed step {getattr(entry, 'id', '?')}@{mode} cannot bind the local "
                f"reference {canon!r}"
            )
        payload[remote_param] = params[canon]
    for hint_key, hint_value in (backend_spec.hints or {}).items():
        if hint_key == "guidance_scale_override":
            payload["guidance_scale"] = hint_value
        else:
            payload.setdefault(hint_key, hint_value)
    return backend_spec.endpoint, payload


def _complete_managed_wavespeed(managed: Any, client: HttpClient, endpoint: str,
                                api_key: str, *, wait: int | None) -> dict[str, Any]:
    """Complete one approved WaveSpeed step through the host's C25-03 store.

    The prediction id is acknowledged durably before the first poll; a restart
    reattaches to it without a second submit. Only the approved outbound fields
    travel, so the request cannot drift from its approval.
    """
    from astrid.core.execution.managed_service import ManagedProviderTransport, complete_step

    def submit_fn(fields: dict[str, Any]) -> str:
        return wavespeed_submit(client, endpoint, dict(fields), api_key)["prediction_id"]

    def poll_fn(call_id: str) -> dict[str, Any]:
        return wavespeed_poll(
            client,
            {"prediction_id": call_id,
             "result_url": f"{WAVESPEED_API_URL}/api/v3/predictions/{call_id}/result"},
            api_key,
            max_wait_sec=wait or 600,
        )

    transport = ManagedProviderTransport(
        provider=managed.step.approval.provider,
        operation=managed.step.approval.operation,
        submit_fn=submit_fn,
        poll_fn=poll_fn,
    )
    reply, _first = complete_step(
        managed.step, managed.journal, transport,
        outbound=dict(managed.step.approval.outbound),
        input_digests=managed.input_digests,
    )
    return dict(reply["result"])


# ---------------------------------------------------------------------------
# WavespeedBackend
# ---------------------------------------------------------------------------


class WavespeedBackend(BackendAdapter):
    """Cloud generation backend via the WaveSpeedAI HTTP API.

    Uses the shared :class:`HttpClient` so tests can mock transport
    (same pattern as :class:`~astrid.core.generation.backends.fal.FalBackend`).

    Parameters:
        env_file: Optional path to a ``.env`` file holding ``WAVESPEED_API_KEY``.
        client: Inject a mock :class:`HttpClient` for testing.
    """

    #: Default canonical→remote parameter name mapping per mode.
    DEFAULT_PARAM_MAP: dict[str, dict[str, str]] = {
        # ── Audio modes ────────────────────────────────────────────────
        "music": {
            "prompt": "prompt",
            "lyrics_prompt": "lyrics",
            "instrumental": "is_instrumental",
        },
    }

    def __init__(
        self,
        env_file: Path | None = None,
        client: HttpClient | None = None,
    ) -> None:
        self._env_file = env_file
        self._client = client or default_client()
        self._api_key: str | None = None

    def _resolve_api_key(self) -> str:
        """Return ``WAVESPEED_API_KEY`` from Astrid's shared credential resolver."""
        if self._api_key is None:
            self._api_key = load_provider_key("wavespeed", env_file=self._env_file)
            self._client.register_secret(self._api_key)
        return self._api_key

    def generate(
        self,
        entry: ModelEntry,
        mode: str,
        params: dict[str, Any],
        out_dir: Path,
        *,
        managed: Any | None = None,
    ) -> GenerationResult:
        mode_spec = entry.modes[mode]
        backend_spec: BackendSpec = mode_spec.backends["wavespeed"]
        endpoint = backend_spec.endpoint
        param_map: dict[str, str] = dict(backend_spec.param_map)
        if not param_map:
            param_map = dict(self.DEFAULT_PARAM_MAP.get(mode, {}))

        api_key = self._resolve_api_key()

        # --- compute applied / dropped feature lists -------------------------
        applied_features, dropped_features = split_feature_support(params, mode_spec.supports)

        # --- build payload ---------------------------------------------------
        payload: dict[str, Any] = {}
        for canon, remote_param in param_map.items():
            if canon == "count":
                continue  # count is managed by the executor loop
            if canon not in params:
                continue
            value = params[canon]
            if value is None:
                continue
            payload[remote_param] = value

        # Apply backend hints (declarative model/endpoint overrides).
        if backend_spec.hints:
            for hint_key, hint_value in backend_spec.hints.items():
                if hint_key == "guidance_scale_override":
                    payload["guidance_scale"] = hint_value
                else:
                    payload.setdefault(hint_key, hint_value)

        # --- submit + poll ---------------------------------------------------
        t0 = time.monotonic()
        if managed is not None:
            result = _complete_managed_wavespeed(managed, self._client, endpoint, api_key, wait=None)
        else:
            result = wavespeed_submit_and_poll(
                self._client,
                endpoint,
                payload,
                api_key,
            )
        duration_ms = int((time.monotonic() - t0) * 1000)

        # --- extract metadata ------------------------------------------------
        seed_used: int = params.get("seed", 0)
        cost_usd: float | None = None
        request_id: str | None = result.get("request_id")

        # WaveSpeed predictions may carry a recorded cost; prefer it.
        if isinstance(result.get("cost"), (int, float)):
            cost_usd = float(result["cost"])
        elif backend_spec.price is not None:
            if backend_spec.price.unit == "second":
                duration_s = params.get("duration") or 0
                cost_usd = duration_s * backend_spec.price.usd
            else:
                cost_usd = len(_extract_asset_urls(result)) * backend_spec.price.usd

        # --- download outputs ------------------------------------------------
        out_dir = out_dir.resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        asset_urls = _extract_asset_urls(result)
        image_paths: list[Path] = []
        for idx, url in enumerate(asset_urls):
            try:
                suffix = _guess_suffix(url)
                dst = out_dir / f"output_{idx:03d}{suffix}"
                dst, data = download_output(
                    self._client, url, dst, timeout=300,
                    max_bytes=DEFAULT_OUTPUT_MAX_BYTES, fallback_suffix=".mp3",
                    unique=True,
                )
            except Exception as exc:
                raise ValueError(
                    f"Failed to download wavespeed result output {idx}: {exc}"
                ) from exc
            image_paths.append(dst)

        return GenerationResult(
            image_paths=image_paths,
            seed_used=seed_used,
            model_actual=endpoint,
            cost_usd=cost_usd,
            duration_ms=duration_ms,
            applied_features=applied_features,
            dropped_features=dropped_features,
            request_id=request_id,
            source_urls=list(asset_urls),
            error=None,
        )


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _extract_asset_urls(result: dict[str, Any]) -> list[str]:
    """Extract audio/video/image URLs from a WaveSpeed prediction result.

    Handles the completed-result shapes WaveSpeed returns: ``outputs`` as a
    list of ``{"audio": {"url": ...}}`` items (or dicts carrying a ``url``),
    a single ``audio`` object, and the generic URL-key fallback scan.
    """
    urls: list[str] = []

    outputs = result.get("outputs")
    if isinstance(outputs, list):
        for item in outputs:
            if isinstance(item, str):
                urls.append(item)
                continue
            if isinstance(item, dict):
                audio = item.get("audio")
                if isinstance(audio, dict) and isinstance(audio.get("url"), str):
                    urls.append(audio["url"])
                    continue
                direct = item.get("url")
                if isinstance(direct, str):
                    urls.append(direct)
                    continue
                nested = item.get("output")
                if isinstance(nested, dict) and isinstance(nested.get("url"), str):
                    urls.append(nested["url"])
        if urls:
            return urls
    elif isinstance(outputs, dict):
        audio = outputs.get("audio")
        if isinstance(audio, dict) and isinstance(audio.get("url"), str):
            urls.append(audio["url"])
            return urls

    # Single audio object
    audio = result.get("audio")
    if isinstance(audio, dict) and isinstance(audio.get("url"), str):
        urls.append(audio["url"])
        return urls

    # output object / direct URL string
    output = result.get("output")
    if isinstance(output, dict) and isinstance(output.get("url"), str):
        urls.append(output["url"])
        return urls
    if isinstance(output, str):
        urls.append(output)
        return urls

    # Last resort: scan for any key ending with "url" or "urls"
    for key, value in result.items():
        if key.endswith("url") and isinstance(value, str):
            urls.append(value)
        elif key.endswith("urls") and isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    urls.append(item)
    return urls


def _guess_suffix(url: str) -> str:
    """Guess a file extension from a URL path."""
    return output_suffix(url, fallback=".mp3")

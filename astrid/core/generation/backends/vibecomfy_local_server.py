"""Attach-only helpers for a user's already-running, loopback ComfyUI."""

from __future__ import annotations

import asyncio
import io
import json
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

from ..vibecomfy_runtime_root import vibecomfy_runtime_root
from .comfy_target import (
    ComfyEventStream,
    ComfyTarget,
    ComfyTargetClient,
    validate_identity,
)
from .comfy_target import (
    validate_attached_url as validate_comfy_url,
)

__all__ = [
    "cleanup_prompts", "upload_image", "upload_media", "validate_comfy_url",
    "validate_identity", "validate_output_directory",
    "TargetRuntimeClient", "AttachedArtifacts",
]


def _comfy_rejection_body(exc: HTTPError) -> dict[str, Any] | None:
    """Read a refused prompt body once, leaving it readable for ComfyUI's own report.

    ``HTTPError.read`` is bound to the response when the error is built, so the
    file object and the bound reader both take a fresh copy of the body: the
    runtime's queue-failure report reads the same refusal after this.
    """
    raw = exc.read()
    if not raw:
        return None
    exc.fp = io.BytesIO(raw)
    exc.read = exc.fp.read
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


class TargetRuntimeClient:
    """Adapt the selected G22 client to VibeComfy's existing async runner.

    ComfyUI is the validator of last resort, so the structured refusal it answers
    a refused ``/prompt`` with is kept here — the 400 body, or the ``node_errors``
    beside an accepted envelope — for the engine to report in Astrid's words
    instead of ComfyUI's payload.

    Completion is pushed: the attempt subscribes to the engine's event stream
    before it submits, and ``await_prompt_completion`` returns when the engine
    announces this prompt's terminal event, so the runner reads the final
    history entry once instead of polling it.
    """

    def __init__(self, client: ComfyTargetClient, *, on_event: Any = None) -> None:
        self.client = client
        self.server_url = client.http_origin
        self.rejection: dict[str, Any] | None = None
        # This attempt's subscription, opened before the prompt is submitted.
        self.events: ComfyEventStream | None = None
        # The run's observer: every event read on that subscription — each
        # progress step, each preview — is handed to it as it arrives.
        self.on_event = on_event

    async def _post_prompt(self, prompt: dict[str, Any]) -> Any:
        self._subscribe_before_submit()
        payload: dict[str, Any] = {"prompt": prompt}
        # The engine routes a prompt's events to the client id its POST names:
        # a subscription the submitted body does not name never hears its own
        # prompt, and the wait for its terminal event runs to the deadline.
        if self.events is not None:
            payload["client_id"] = self.events.client_id
        try:
            result = await asyncio.to_thread(self.client.submit_prompt, payload)
        except HTTPError as exc:
            self.rejection = _comfy_rejection_body(exc)
            raise
        if isinstance(result, dict) and result.get("node_errors"):
            self.rejection = result
        return result

    def _subscribe_before_submit(self) -> None:
        """Open the event socket, or leave this attempt on the history poll."""
        try:
            self.events = self.client.open_event_stream(on_event=self.on_event)
        except Exception:  # noqa: BLE001 -- a route with no socket keeps the history poll
            self.events = None

    async def await_prompt_completion(self, prompt_id: str, *, deadline: float, on_event: Any = None) -> None:
        """Return once the engine announces this prompt's terminal event.

        Every event read on the way is handed to ``on_event`` — this call's
        observer, else the one this attempt was opened with — so the caller
        follows the run instead of hearing only that it ended. Every read is
        bounded by ``deadline``. A caller whose attempt has no subscription
        gets ``PushUnavailable`` and polls the engine's history instead.
        """
        stream = self.events
        if stream is None:
            raise _push_unavailable("no engine event subscription was opened before this prompt")
        await asyncio.to_thread(stream.wait_for_prompt, prompt_id, deadline=deadline, on_event=on_event)

    async def history(self, prompt_id: str) -> Any:
        return await asyncio.to_thread(self.client.history, prompt_id)


def _push_unavailable(detail: str) -> Exception:
    """The runner's own refusal type: completion falls back to the history poll."""
    from vibecomfy.runtime.client import PushUnavailable

    return PushUnavailable(detail)


class AttachedArtifacts:
    """Use the runner's existing attributed-artifact seam with G22 /view custody."""

    def __init__(self, client: ComfyTargetClient, *, legacy_output_directory: str = "") -> None:
        if client.target.kind != "attached":
            raise ValueError("attached artifact custody requires an attached target")
        self.client = client
        self.server_url = client.http_origin
        self.legacy_output_directory = Path(legacy_output_directory) if legacy_output_directory else None

    def describe(self) -> dict[str, Any]:
        return {"transport": "comfy-http-view", "target_kind": "attached",
                "endpoint_url": self.client.target.url}

    async def download_artifacts(self, *, local_root: Path) -> dict[str, Any]:
        from .comfy_target import validate_output_descriptor

        root = Path(local_root)
        attempt = json.loads((root.parent / "attempt.json").read_text(encoding="utf-8"))
        prompt_id = attempt.get("prompt_id")
        if (not isinstance(prompt_id, str)
                or prompt_id not in self.client._witnessed_prompts):
            raise ValueError("artifact custody requires this attempt's witnessed prompt")
        artifacts = attempt.get("artifacts")
        if not isinstance(artifacts, list) or not artifacts:
            raise ValueError("accepted history has no attributed artifacts")
        root.mkdir(parents=True, exist_ok=False)
        seen = set()
        for artifact in artifacts:
            descriptor = artifact.get("descriptor") if isinstance(artifact, dict) else None
            filename, subfolder, kind = validate_output_descriptor(descriptor)
            if self.legacy_output_directory is not None and kind == "output":
                # Preserve the legacy caller's safety constraint, without
                # treating its shared folder as artifact custody or reading
                # any bytes from it. New attached callers need no folder.
                candidate = self.legacy_output_directory / subfolder / filename
                if (any(part.is_symlink() for part in (candidate, *candidate.parents))
                        or not candidate.resolve().is_relative_to(self.legacy_output_directory)):
                    raise ValueError("legacy output descriptor is an unsafe symlink or escaped path")
            relative = Path(kind) / subfolder / filename
            if relative in seen:
                raise ValueError("accepted output descriptors are ambiguous")
            seen.add(relative)
            await asyncio.to_thread(self.client.download_output, descriptor, root / relative)
        return {"status": "retrieved", "local_root": str(root), **self.describe()}


def validate_output_directory(value: str, attempt_root: Path) -> str:
    if not value:
        return ""
    path = Path(value)
    if (not path.is_absolute() or not path.is_dir()
            or any(part.is_symlink() for part in (path, *path.parents))):
        raise ValueError("comfy_output_dir must be an absolute, existing, non-symlink directory")
    resolved = path.resolve(strict=True)
    if resolved.is_relative_to(attempt_root.resolve()):
        raise ValueError("comfy_output_dir must be outside the attempt root")
    return str(resolved)


def _request(url: str, path: str, payload: Any = None) -> Any:
    client = ComfyTargetClient(ComfyTarget(url, "attached"))
    if path == "/prompt" and payload is not None:
        return client.submit_prompt(payload)
    if path.startswith("/history/") and payload is None:
        return client.history(path.removeprefix("/history/"))
    return client.request_json(path, payload, timeout=5)


def upload_image(url: str, source: Path, *, task_id: str) -> str:
    return upload_media(url, source, task_id=task_id, kind="image")


def upload_media(
    url: str, source: Path, *, task_id: str, kind: str = "image",
    expected_sha256: str | None = None,
) -> str:
    """Upload verified media using the shared attach-only HTTP client."""
    return ComfyTargetClient(ComfyTarget(url, "attached")).upload_media(
        source, task_id=task_id, kind=kind, expected_sha256=expected_sha256,
    )


def cleanup_prompts(url: str, destination: Path, *, confirm: bool = False, timeout: float = 5.0) -> None:
    """Cancel only prompts witnessed in this attempt's private VibeComfy journal.

    This is safe to repeat after child termination: it neither clears a queue
    nor frees models. The host repeats it after the child has stopped, covering
    SIGKILL/crashes and acceptance that raced with an earlier cancel request.
    """
    client = ComfyTargetClient(ComfyTarget(url, "attached"))
    runs = vibecomfy_runtime_root(destination) / "out" / "runs"
    for path in runs.glob("*/attempt.json"):
        if (path.is_symlink() or not path.is_file()
                or any(part.is_symlink() for part in path.parents)
                or not (path.resolve().is_relative_to(destination.resolve())
                        or path.resolve().is_relative_to(Path(vibecomfy_runtime_root(destination)).resolve()))):
            raise ValueError("local_server attempt journal escaped attempt custody")
        attempt = json.loads(path.read_text(encoding="utf-8"))
        acceptance = attempt.get("queue_acceptance", {})
        prompt_id = acceptance.get("prompt_id")
        status = acceptance.get("status")
        if confirm and status == "not_attempted":
            terminal = attempt.get("terminal") or {}
            # A prepared journal can survive a signal after POST but before
            # acceptance is persisted. Absence of a prompt id is no drainage proof.
            if terminal.get("phase") not in {"dependencies", "reconciliation", "authorization"}:
                raise ValueError("local_server prepared prompt outcome remains unconfirmed")
        if confirm and (status not in {"not_attempted", "rejected", "accepted"}
                        or status == "accepted" and (not isinstance(prompt_id, str) or not prompt_id)):
            raise ValueError("local_server prompt acceptance remains unconfirmed")
        if status != "accepted" or not isinstance(prompt_id, str) or not prompt_id:
            continue
        client.witness_prompt(prompt_id)
        client.cancel_prompt(prompt_id)
        if confirm:
            deadline = time.monotonic() + timeout
            while True:
                queue = client.request_json("/queue")
                identities: set[str] = set()
                for key in ("queue_running", "queue_pending"):
                    rows = queue.get(key) if isinstance(queue, dict) else None
                    if (not isinstance(rows, list) or any(not isinstance(row, list) or len(row) < 2
                                                         or not isinstance(row[1], str) for row in rows)):
                        raise ValueError("local_server prompt drainage has invalid queue identities")
                    identities.update(row[1] for row in rows)
                if prompt_id not in identities:
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError("local_server owned prompt has not drained")
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))

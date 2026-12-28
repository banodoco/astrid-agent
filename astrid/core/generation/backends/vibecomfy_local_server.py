"""Attach-only helpers for a user's already-running, loopback ComfyUI."""

from __future__ import annotations

import asyncio
import contextvars
import io
import json
import threading
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

from astrid.core.generation.engine_contracts import TransportError

from ..vibecomfy_runtime_root import vibecomfy_runtime_root
from .comfy_target import (
    ComfyEventStream,
    ComfyRequestNotStarted,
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
        # The holder that owns this attempt's guarded transport pair, if the
        # selected target is served by one held session. ``None`` keeps today's
        # per-attempt transport, which owns no generation and no recovery.
        self.session = client.held_session
        self._attempt = None
        self._progress = None
        self._on_event = on_event
        self._recovery = None
        self._released = False
        self._history_readiness = None
        self._ready_history = None
        self.evidence = dict(getattr(client, "transport_evidence", {}))
        if self.session is not None:
            self.evidence.update(mode="held", target_generation=client.generation.identity,
                                 target_identity="unverified")

    async def _post_prompt(self, prompt: dict[str, Any]) -> Any:
        if self.session is not None:
            return await self._post_held_prompt(prompt)
        self._subscribe_before_submit()
        try:
            result = await asyncio.to_thread(self.client.submit_prompt, {"prompt": prompt})
        except HTTPError as exc:
            self.rejection = _comfy_rejection_body(exc)
            raise
        if isinstance(result, dict) and result.get("node_errors"):
            self.rejection = result
        return result

    async def _post_held_prompt(self, prompt: dict[str, Any]) -> Any:
        """Submit once through the shared held transport, witnessing its reply."""
        if self._released:
            raise TransportError("Comfy attempt is released")
        body = self.client._begin_prompt({"prompt": prompt})

        async def post():
            self._attempt = await self.session.attempt(self.client)
            result = await self._attempt._post_prompt(body["prompt"])
            if not isinstance(result, dict):
                raise ValueError("Comfy prompt acceptance is not an object")
            # An acknowledgement that races retirement is still a witness for
            # this old attempt; it is never a licence to post again.
            self.client.witness_prompt(result.get("prompt_id"))
            if self._on_event is not None:
                self._progress = asyncio.create_task(self._consume_events())
            return result

        try:
            return await self.session.wait(post())
        except ComfyRequestNotStarted as exc:
            exc.prompt_not_started = True
            raise
        except HTTPError as exc:
            if exc.code in {400, 401, 403, 404, 422}:
                raise
            raise self.client._unknown_acceptance() from exc
        except Exception as exc:
            raise self.client._unknown_acceptance() from exc

    async def _consume_events(self):
        while True:
            event = await self._attempt.next_event()
            if event is None:
                return
            data = event.get("data", {})
            if not self.client.owns_prompt(data.get("prompt_id")):
                continue
            try:
                # VibeComfy coalesces into one slot. Slow display work cannot
                # block its socket reader, history-ready event or worker exit.
                await self._publish_event(event)
            except Exception:  # noqa: BLE001 - an advisory consumer cannot fail terminal custody
                pass  # Progress is advisory; terminal custody is not.

    async def _publish_event(self, event):
        loop = asyncio.get_running_loop()
        finished = loop.create_future()
        context = contextvars.copy_context()

        def finish():
            if not finished.done():
                finished.set_result(None)

        def publish():
            try:
                if not self._released:
                    context.run(self._on_event, event)
            except Exception:  # noqa: BLE001 - consumer errors are advisory
                pass
            finally:
                try:
                    loop.call_soon_threadsafe(finish)
                except RuntimeError:
                    pass  # The owning job already closed its event loop.

        # ThreadPoolExecutor joins its workers at interpreter exit, even after
        # cancelling the awaiting task. One active daemon callback per attempt avoids
        # making a stalled display consumer part of the job's terminal path.
        # Awaiting this callback leaves subsequent events in Vibe's single slot.
        threading.Thread(target=publish, name="comfy-progress", daemon=True).start()
        await finished

    async def history_ready(self, prompt_id: str) -> bool:
        if not self.client.owns_prompt(prompt_id):
            raise ValueError("runtime history requires this attempt's witnessed prompt")
        if self.session is None:
            return False
        if self._history_readiness is not None:
            return self._history_readiness
        ready = await self.session.wait(self._attempt.history_ready(prompt_id))
        if not ready or self.client.generation.retired:
            self._recovery_client(prompt_id)
            self._history_readiness = False
            return False
        # Some older servers announce node=null before persisting history.
        # Check once and cache the response for Vibe's unchanged decoder. An
        # empty or explicitly non-terminal entry selects its bounded poll;
        # all malformed/status/output checks remain the decoder's authority.
        history = await self.history(prompt_id)
        self._ready_history = (history, self._recovery or self.client)
        entry = history.get(prompt_id) if isinstance(history, dict) else None
        status = entry.get("status") if isinstance(entry, dict) else None
        early = history == {} or (isinstance(status, dict)
                                  and status.get("status_str") in {"pending", "queued", "running"})
        if early:
            self.evidence.update(mode="bounded-poll-early-ready",
                                 reason="Comfy history-ready event preceded terminal history")
        self._history_readiness = not early
        return self._history_readiness

    def _recovery_client(self, prompt_id):
        if not self.client.owns_prompt(prompt_id):
            raise ValueError("reconciliation requires this attempt's witnessed prompt")
        if self._recovery is None:
            # No shared witness set, submission capability, target facts or
            # upload cache is transferred to this bounded recovery connection.
            self._recovery = ComfyTargetClient(self.client.target)
            self._recovery._prompt_attempted = True
            self._recovery.witness_prompt(prompt_id)
            import uuid
            self.evidence.update(mode="bounded-poll-disconnect", recovery_generation=uuid.uuid4().hex,
                                 reason=self.client.generation.reason)
        if not self._recovery.owns_prompt(prompt_id):
            raise ValueError("reconciliation belongs to another prompt")
        return self._recovery

    def artifact_client(self, prompt_id):
        if self.session is not None and self.client.generation.retired:
            return self._recovery_client(prompt_id)
        return self.client

    def _subscribe_before_submit(self) -> None:
        """Open the event socket, or leave this attempt on the history poll."""
        if self.evidence.get("mode") == "bounded-poll-incompatible":
            # The held session already refused this route's websocket before
            # any prompt was written, so completion is the bounded history
            # poll: re-opening the route that was just refused would only
            # spend a second socket on a known-incompatible engine.
            self.events = None
            return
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
        if self.session is None:
            return await asyncio.to_thread(self.client.history, prompt_id)
        if not self.client.owns_prompt(prompt_id):
            raise ValueError("runtime history requires this attempt's witnessed prompt")
        if self._ready_history is not None:
            (history, source), self._ready_history = self._ready_history, None
            if source.generation is None or not source.generation.retired:
                return source._current(history)
        if self._attempt is None:
            return await asyncio.to_thread(self.client.history, prompt_id)
        if self.client.generation.retired:
            return await asyncio.to_thread(self._recovery_client(prompt_id).history, prompt_id)
        try:
            result = await self.session.wait(self._attempt.history(prompt_id))
            return self.client._current(result)
        except (TransportError, OSError, ValueError):
            if not self.client.generation.retired:
                raise
            return await asyncio.to_thread(self._recovery_client(prompt_id).history, prompt_id)

    async def release_attempt(self):
        if self._released:
            return
        self._released = True
        if self.session is not None and self._attempt is not None:
            async def release():
                self._attempt.release()
                if self._progress is not None:
                    self._progress.cancel()
                    await asyncio.gather(self._progress, return_exceptions=True)
            await self.session.wait(release())


def _push_unavailable(detail: str) -> Exception:
    """The runner's own refusal type: completion falls back to the history poll."""
    from vibecomfy.runtime.client import PushUnavailable

    return PushUnavailable(detail)


class AttachedArtifacts:
    """Use the runner's existing attributed-artifact seam with G22 /view custody."""

    def __init__(self, client: ComfyTargetClient, *, legacy_output_directory: str = "",
                 runtime_client=None) -> None:
        if client.target.kind != "attached":
            raise ValueError("attached artifact custody requires an attached target")
        self.client = client
        self.runtime_client = runtime_client
        self.server_url = client.http_origin
        self.legacy_output_directory = Path(legacy_output_directory) if legacy_output_directory else None

    def describe(self) -> dict[str, Any]:
        return {"transport": "comfy-http-view", "target_kind": "attached",
                "endpoint_url": self.client.target.url,
                **({"connection": dict(self.runtime_client.evidence)} if self.runtime_client is not None else {})}

    async def download_artifacts(self, *, local_root: Path) -> dict[str, Any]:
        from .comfy_target import validate_output_descriptor

        root = Path(local_root)
        attempt = json.loads((root.parent / "attempt.json").read_text(encoding="utf-8"))
        prompt_id = attempt.get("prompt_id")
        acceptance = attempt.get("queue_acceptance")
        if (not isinstance(prompt_id, str)
                or not isinstance(acceptance, dict)
                or acceptance.get("status") != "accepted"
                or acceptance.get("prompt_id") != prompt_id
                or not self.client.owns_prompt(prompt_id)):
            raise ValueError("artifact custody requires this attempt's witnessed prompt")
        artifacts = attempt.get("artifacts")
        if not isinstance(artifacts, list) or not artifacts:
            raise ValueError("accepted history has no attributed artifacts")
        root.mkdir(parents=True, exist_ok=False)
        seen = set()
        receipts = {}

        async def download(client, descriptor, relative):
            # Older adapters retain the original two-argument operation. Only
            # a downloader advertising receipts may hand one across custody.
            import inspect
            method = client.download_output
            options = {}
            if "receipt_callback" in inspect.signature(method).parameters:
                options = {"prompt_id": prompt_id, "receipt_callback":
                    lambda receipt: receipts.update({relative.as_posix(): receipt})}
            await asyncio.to_thread(method, descriptor, root / relative, **options)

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
            download_client = (self.runtime_client.artifact_client(prompt_id)
                               if self.runtime_client is not None else self.client)
            try:
                await download(download_client, descriptor, relative)
            except (TransportError, ValueError):
                if (self.runtime_client is None or download_client is not self.client
                        or self.client.generation is None or not self.client.generation.retired):
                    raise
                await download(self.runtime_client.artifact_client(prompt_id), descriptor, relative)
        return {"status": "retrieved", "local_root": str(root),
                **({"output_receipts": receipts} if receipts else {}), **self.describe()}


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

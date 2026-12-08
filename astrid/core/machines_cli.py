"""``astrid machines``: rented generation machines (Plan 32 T5d).

    astrid machines [--json]          live and recently ended leases
    astrid machines status [--json]   the same listing, by name
    astrid machines release <id>      release one live machine (through the host's lease owner)

Each row: id (the machine id; RunPod: pod id), kind, gpu, state, release time,
minutes left, estimated cost so far, hourly rate, end reason. The list reads the
lease journal only; it never calls the provider and never takes the account lock.
Release uses the retained host owner, with a local handoff if Runtime refuses
the release task for insufficient storage.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence, cast

from astrid.core.generation import cli_shared


def _leases() -> list[dict[str, Any]]:
    from astrid.packs.runpod.machine import journal_leases

    return journal_leases()


_HOST_ONLY_WARNING = "{id}: this pod can't stop itself; Astrid stops it at its deadline while this computer is running."


def render(rows: Sequence[dict[str, Any]]) -> str:
    header = ["ID", "KIND", "GPU", "STATE", "RELEASES (UTC)", "MIN LEFT",
              "COST EST. (USD)", "RATE (USD/HR)", "LAST JOB", "PREPARATION", "RELEASE CAUSE", "ENDED"]
    body = [[str(r.get("id") or "-"), str(r.get("kind") or "-"), str(r.get("gpu") or "-"),
             str(r.get("state") or "-"), cli_shared._when(r.get("release_at")),
             "-" if r.get("minutes_left") is None else f"{float(r['minutes_left']):.1f}",
             f"{float(r.get('cost_usd') or 0):.2f}",
             "-" if r.get("hourly_usd") is None else f"{float(r['hourly_usd']):.2f}",
             str((r.get("last_job") or {}).get("outcome") or "-"),
             str(r.get("preparation_state") or "-"), str(r.get("release_reason") or "-"),
             str(r.get("ended") or "-")] for r in rows]
    widths = [max([len(header[i])] + [len(row[i]) for row in body]) for i in range(len(header))]
    lines = ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)) for row in [header, *body]]
    live = sum(1 for r in rows if r.get("live"))
    unprotected = [_HOST_ONLY_WARNING.format(id=r.get("id")) for r in rows
                   if r.get("live") and r.get("self_stop") is False]
    return "\n".join([*lines, *unprotected, f"{live} live, {len(rows) - live} ended. Cost is estimated spend so far.\nAutomatic release only happens while the owning Astrid host is running."])


# One bounded log segment and journal/receipt writes, above Runtime's own floor.
_RELEASE_STORAGE_MARGIN_BYTES = 64 * 1024**2


def _runtime_storage_root() -> Path:
    from astrid.runtime_cli import RuntimeCLI, RuntimeCLIError
    from astrid.sdk.storage_root import resolve_runtime_data_root

    try:
        result = RuntimeCLI().inspect(support_root=resolve_runtime_data_root(), timeout=5.0)
    except (OSError, RuntimeCLIError) as exc:
        raise ValueError("cannot verify free disk on the Runtime data volume; run `astrid doctor` before claiming a machine") from exc
    root = result.data.get("realm_root") if result.ok and isinstance(result.data, Mapping) else None
    if not isinstance(root, str) or not Path(root).is_absolute() or not Path(root).is_dir():
        raise ValueError("cannot verify free disk on the Runtime data volume; run `astrid doctor` before claiming a machine")
    return Path(root)


def _assert_release_storage_reserve() -> None:
    from runtime_protocol.storage import free_disk_floor_bytes

    root = _runtime_storage_root()
    available = int(shutil.disk_usage(root).free)
    floor = free_disk_floor_bytes()
    if available < floor + _RELEASE_STORAGE_MARGIN_BYTES:
        raise ValueError(
            f"free {available / 1e9:.2f} GB; the Runtime needs {floor / 1024**3:g} GiB free "
            "plus 64 MiB to run and to release. Free disk space on the Runtime data volume before claiming a machine."
        )


def _storage_admission_refusal(error: Any) -> bool:
    """Recognize the structured Runtime conflict, including SDK error envelopes."""
    if not isinstance(error, Mapping):
        envelope = getattr(error, "to_envelope", None)
        error = envelope() if callable(envelope) else {
            "code": getattr(error, "code", None), "details": getattr(error, "details", None),
        }
    details = error.get("details")
    if (error.get("code") == "conflict" and isinstance(details, Mapping)
            and details.get("reason") == "insufficient_storage"):
        return True
    issues = error.get("issues")
    return isinstance(issues, list) and any(_storage_admission_refusal(issue) for issue in issues)


def _storage_claim_refusal(task: Any, capability_id: str | None) -> bool:
    from astrid.sdk.task_spec import task_executable_spec

    if not isinstance(task, Mapping):
        return False
    spec = task_executable_spec(task) or {}
    capability = task.get("capability_id") or task.get("capability") or spec.get("capability_id")
    return (capability_id is not None and capability == capability_id and task.get("state", task.get("status")) == "queued"
            and not task.get("attempt_id") and not task.get("kernel_attempt_id")
            and task.get("waiting_reason") == "insufficient_storage")


def _release_storage_refusal(result: Any, capability_id: str | None) -> bool:
    if capability_id is None or getattr(result, "capability_id", None) != capability_id or getattr(result, "kernel_attempt_id", None):
        return False
    raw = getattr(result, "raw_result", {})
    task = raw.get("task") if isinstance(raw, Mapping) else None
    if isinstance(task, Mapping):
        return _storage_claim_refusal(task, capability_id)
    return getattr(result, "ok", True) is False and _storage_admission_refusal(getattr(result, "error", None))


class _ReleaseStorageRefusal(RuntimeError):
    def __init__(self, task_id: str | None = None):
        super().__init__("Runtime refused release for insufficient storage")
        self.task_id = task_id


def _runtime_release(machine_id: str, capability_id: str, direct_release: Callable[[], None]) -> Any:
    """Observe a refused claim with the existing follower, then stop billing locally."""
    from astrid.sdk import AstridClient
    from astrid.sdk.exceptions import AstridSDKError
    from astrid.sdk.generation import GenerationFacade
    from astrid.sdk.invocation import _observe_task_invocation
    from astrid.sdk.workspace_client import WorkspaceClientError

    with AstridClient.open_from_launcher() as client:
        try:
            try:
                result = GenerationFacade().release(engine="comfyui", placement="runpod", machine_id=machine_id,
                                                    client=client, wait=False)
            except (WorkspaceClientError, AstridSDKError) as exc:
                if _storage_admission_refusal(exc):
                    raise _ReleaseStorageRefusal from exc
                raise
            if _release_storage_refusal(result, capability_id):
                raise _ReleaseStorageRefusal(getattr(result, "kernel_task_id", None))
            if not getattr(result, "ok", True) or not getattr(result, "kernel_task_id", None):
                return result
            task_id, run_id = result.kernel_task_id, result.kernel_run_id or result.run_id

            def observe(task):
                if task.get("task_id") == task_id and task.get("run_id") == run_id and _storage_claim_refusal(task, capability_id):
                    raise _ReleaseStorageRefusal(task_id)

            return _observe_task_invocation(
                client, capability_id=capability_id, capability_type=result.capability_type, native_kind=result.native_kind,
                task_id=task_id, run_id=run_id, initial_raw_result=result.raw_result,
                attempt_id=result.kernel_attempt_id or "", wait=True, owner_tick=observe,
                discover_managed_outputs=False,
            )
        except _ReleaseStorageRefusal as refusal:
            # A further Runtime call must never stand between this refusal and
            # stopping paid custody. Retire the queued task after exact release.
            direct_release()
            if refusal.task_id:
                _retire_storage_refused_release(client, refusal.task_id)
            return None


def _retire_storage_refused_release(client: Any, task_id: str) -> None:
    from astrid.sdk.exceptions import AstridSDKError
    from astrid.sdk.workspace_client import WorkspaceClientError

    try:
        result = client.tasks.cancel(task_id, idempotency_key=f"release-low-disk-{uuid.uuid4().hex}")
        if getattr(result, "ok", True) is False:
            print(f"could not retire queued release task {task_id}; inspect it after release", file=sys.stderr)
    except (WorkspaceClientError, AstridSDKError, OSError):
        print(f"could not retire queued release task {task_id}; inspect it after release", file=sys.stderr)


def _release(machine_id: str, *, as_json: bool, release: Callable[[], Any] | None) -> int:
    rows = _leases()
    live = [row for row in rows if row.get("live")]
    machine = next((row for row in live if row.get("id") == machine_id), None)
    ended = next((row for row in rows if row.get("id") == machine_id
                  and row.get("live") is False and row.get("state") == "ended"), None)
    if machine is None and ended is not None:
        print(json.dumps({"ok": True, "machine": ended}, sort_keys=True, default=str) if as_json
              else f"already released {machine_id}")
        return 0
    if machine is None:
        message = (f"no live machine {machine_id!r}; live machines: "
                   f"{', '.join(row['id'] for row in live) or 'none'}; check current IDs with `astrid machines`")
        print(json.dumps({"ok": False, "error": message}) if as_json else message)
        return 2
    capability_id = machine.get("release_capability_id")

    def direct_release() -> None:
        from astrid.core.execution.machine_run import resolve_machine

        owner = resolve_machine(machine["kind"])
        receipt = owner.release_after_storage_refusal(machine_id, machine["lease"])
        notice = f"Runtime refused the release task for low disk; released pod {machine_id} directly; receipt at {receipt}"
        print(notice, file=sys.stderr if as_json else sys.stdout)

    try:
        if release is None and not isinstance(capability_id, str):
            raise ValueError("machine contribution did not declare its release capability")
        result = release() if release is not None else _runtime_release(machine_id, cast(str, capability_id), direct_release)
        if _release_storage_refusal(result, capability_id):
            direct_release()
            result = None
    except (OSError, RuntimeError, ValueError) as exc:
        message = f"release of {machine_id} failed: {exc}; check `astrid machines` before retrying"
        print(json.dumps({"ok": False, "error": message}) if as_json else message)
        return 1
    ok = result is None or bool(getattr(result, "ok", True))
    rows = [row for row in _leases() if row.get("id") == machine_id]
    payload = {"ok": ok, "machine": rows[0] if rows else None}
    raw = getattr(result, "raw_result", {})
    settled = raw.get("result", {}) if isinstance(raw, Mapping) else {}
    evidence = settled.get("payload", settled) if isinstance(settled, Mapping) else {}
    operation = evidence.get("target_operation") if isinstance(evidence, Mapping) else None
    if ok and isinstance(operation, Mapping) and operation.get("state") == "absent":
        # Task success proves only that the host found no matching custody.
        # Only this host's ended journal can make that an idempotent release.
        still_live = any(row.get("live") for row in rows)
        already_released = not still_live and any(
            row.get("live") is False and row.get("state") == "ended" for row in rows
        )
        if already_released:
            print(json.dumps(payload, sort_keys=True, default=str) if as_json
                  else f"already released {machine_id}")
            return 0
        message = f"{machine_id} is not held by this host: not released"
        if still_live:
            message += f"; the CLI journal still lists {machine_id} as live"
        message += ("; check `astrid machines`, or run the release from the host that holds it;"
                    " if this host lost the claim, stop the pod in the provider console")
        print(json.dumps({**payload, "ok": False, "error": message}, sort_keys=True, default=str)
              if as_json else message)
        return 1
    if not ok:
        payload["error"] = getattr(result, "error", None)
    print(json.dumps(payload, sort_keys=True, default=str) if as_json
          else (f"released {machine_id}" if ok else f"release of {machine_id} failed: {payload['error']}; check `astrid machines` before retrying"))
    return 0 if ok else 1


def _duration_seconds(value: str) -> float:
    parts = list(re.finditer(r"(\d+(?:\.\d+)?)([smhd])", value.strip().lower()))
    if not parts or "".join(part.group(0) for part in parts) != value.strip().lower():
        raise ValueError("invalid --for duration; use s, m, h or d (for example 30m or 2h)")
    scales = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    seconds = sum(float(part.group(1)) * scales[part.group(2)] for part in parts)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("invalid --for duration; use a finite duration greater than zero (for example 30m or 2h)")
    return seconds


def _keep_consent_data(machine_id: str, hourly_usd: float):
    """Read the private offer digest bound to this exact locally journaled lease."""
    from astrid.packs.runpod.target_selection import canonical_claim_path, read_runpod_preferences

    preferences = read_runpod_preferences()
    path = canonical_claim_path(preferences.provider_account_ref)
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise ValueError("cannot read this machine's saved details; check `astrid machines` before trying keep again") from None
    limits = record.get("paid_limits") if isinstance(record, dict) else None
    if (not isinstance(record, dict) or record.get("pod_id") != machine_id
            or record.get("state") != "claimed" or not isinstance(limits, dict)
            or limits.get("hourly_usd") != hourly_usd
            or not isinstance(limits.get("offer_digest"), str)):
        raise ValueError("machine details changed; check `astrid machines` and try keep again")
    return preferences, limits["offer_digest"]


_KEEP_HANDOFF_GRACE_SECONDS = 900
# Keep rides its own host lane, so this only covers a busy or restarting host.
_KEEP_WAIT_SECONDS = 900.0


def _extend_limit(machine: dict[str, Any]) -> str:
    """The furthest `machines keep` can extend this machine: RunPod's backstop, fixed at claim."""
    ends = machine.get("lifetime_ends_at")
    return f"; can extend to {ends} at most" if ends else ""

_KEEP_BOUND_TEXT = {
    "usd_cap": "the USD cap covers only that long at this machine's rate",
    "consent_deadline": "the keep reached the host late",
    "provider_termination": ("RunPod terminates this pod at {when}, its backstop set at claim from the "
                             "saved budget ceiling (RunPod cannot extend a live pod). Claim a new machine for longer"),
}


def _keep_window_note(result: Any) -> tuple[dict[str, Any] | None, str]:
    """The host's account of which limit set the kept window, and a plain sentence for it."""
    raw = getattr(result, "raw_result", None)
    settled = raw.get("result", {}) if isinstance(raw, dict) else {}
    payload = settled.get("payload", settled) if isinstance(settled, dict) else {}
    window = payload.get("keep_window") if isinstance(payload, dict) else None
    if not isinstance(window, dict) or window.get("bound") in {None, "requested"}:
        return (window if isinstance(window, dict) else None), ""
    try:
        granted = _duration_text(float(window["granted_seconds"]))
        requested = _duration_text(float(window["requested_seconds"]))
    except (KeyError, TypeError, ValueError):
        return window, ""
    reason = _KEEP_BOUND_TEXT.get(str(window["bound"]), str(window["bound"])).format(
        when=window.get("provider_terminate_after") or "its claim-time limit")
    return window, f" Kept for {granted} instead of {requested}: {reason}."


def _keep(machine_id: str, *, for_duration: str | None, until_release: bool,
          max_usd: float, as_json: bool, keep: Callable[..., Any] | None) -> int:
    rows = _leases()
    machine = next((row for row in rows if row.get("id") == machine_id and row.get("live")), None)
    if machine is None:
        live_ids = ", ".join(row["id"] for row in rows if row.get("live")) or "none"
        message = f"no live machine {machine_id!r}; live machines: {live_ids}; check current IDs with `astrid machines`"
        print(json.dumps({"ok": False, "error": message}) if as_json else message)
        return 2
    try:
        seconds = _duration_seconds(for_duration) if for_duration is not None else None
        cap = float(max_usd)
        if not math.isfinite(cap) or cap <= 0:
            raise ValueError("invalid --max-usd; enter a finite USD amount greater than zero")
        rate_value = machine.get("hourly_usd")
        if type(rate_value) not in (int, float):
            raise ValueError("cannot confirm this machine's hourly rate; check `astrid machines` before trying keep again")
        rate = float(rate_value)
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError("cannot confirm this machine's hourly rate; check `astrid machines` before trying keep again")
        _preferences, offer_digest = _keep_consent_data(machine_id, rate)
        from astrid.packs.runpod.target_selection import PaidRunConsent

        now = datetime.now(timezone.utc)
        requested_seconds = seconds if seconds is not None else cap / rate * 3600
        if not math.isfinite(requested_seconds) or requested_seconds <= 0:
            raise ValueError("keep limit is out of range; choose a different duration or USD cap")
        effective_cap = min(cap, requested_seconds * rate / 3600)
        consent_seconds = min(requested_seconds, effective_cap / rate * 3600)
        # Host-side consent validation happens after the task reaches the retained host,
        # which can queue behind a running job or host startup. The grace keeps the
        # full window across that wait; the effective cap still bounds the expiry, and
        # a later arrival is shortened to fit, not refused.
        deadline = (now + timedelta(seconds=consent_seconds + _KEEP_HANDOFF_GRACE_SECONDS)
                    ).isoformat().replace("+00:00", "Z")
        consent = PaidRunConsent(
            invocation_id=f"astrid-machines-keep-{uuid.uuid4().hex}",
            offer_digest=offer_digest,
            max_usd=effective_cap,
            deadline=deadline,
            consent=("paid",),
            preparation_seconds=0,
            execution_seconds=0,
            idle_seconds=consent_seconds,
        )
        if keep is None:
            from astrid.sdk import AstridClient
            from astrid.sdk.generation import GenerationFacade

            def keep(**kwargs):
                with AstridClient.open_from_launcher() as client:
                    return GenerationFacade().keep(client=client, wait=True, timeout_seconds=_KEEP_WAIT_SECONDS, **kwargs)

        result = keep(machine_id=machine_id, consent=consent, until_release=until_release)
    except TimeoutError as exc:
        message = f"keep result is unknown after a timeout; check `astrid machines` before retrying; follow with `astrid machines` ({exc})"
        print(json.dumps({"ok": False, "error": message, "unknown": True}) if as_json else message)
        return 1
    except ValueError as exc:
        message = str(exc)
        print(json.dumps({"ok": False, "error": message}) if as_json else message)
        return 2
    except Exception as exc:  # noqa: BLE001 - report uncertain paid keep outcomes
        if "timeout" in str(exc).lower() or "timed out" in str(exc).lower():
            message = f"keep result is unknown after a timeout; check `astrid machines` before retrying ({exc})"
            print(json.dumps({"ok": False, "error": message, "unknown": True}) if as_json else message)
            return 1
        message = f"keep failed: {exc}; check `astrid machines` before retrying"
        print(json.dumps({"ok": False, "error": message}) if as_json else message)
        return 1

    if not bool(getattr(result, "ok", True)):
        error = getattr(result, "error", None)
        if "timeout" in str(error).lower() or "timed out" in str(error).lower():
            message = "keep result is unknown after a timeout; check `astrid machines` before retrying"
            print(json.dumps({"ok": False, "error": message, "unknown": True}) if as_json else message)
            return 1
        message = f"keep failed: {error}; check `astrid machines` before retrying"
        print(json.dumps({"ok": False, "error": message}) if as_json else message)
        return 1
    updated = next((row for row in _leases() if row.get("id") == machine_id), None)
    if updated is None or updated.get("release_at") is None:
        message = "keep result is unknown; check `astrid machines` before retrying"
        print(json.dumps({"ok": False, "error": message, "unknown": True}) if as_json else message)
        return 1
    window, note = _keep_window_note(result)
    old_release, new_release = machine.get("release_at"), updated.get("release_at")
    total_cap = (window or {}).get("total_max_usd")
    summary = (f"deadline {cli_shared._when(old_release)} -> {cli_shared._when(new_release)} UTC"
               + (f"; total spend cap ${float(total_cap):.2f}" if isinstance(total_cap, (int, float)) else ""))
    shortened = (isinstance(old_release, (int, float)) and isinstance(new_release, (int, float))
                 and new_release < old_release - 1)
    payload = {"ok": True, "machine": updated, "max_usd": effective_cap,
               "requested_max_usd": cap, "until_release": until_release, "keep_window": window,
               "previous_release_at": old_release, "release_at": new_release, "total_max_usd": total_cap}
    print(json.dumps(payload, sort_keys=True, default=str) if as_json else
          f"kept {machine_id}; stops at {cli_shared._when(new_release)} UTC unless extended"
          f"{_extend_limit(updated or {})} "
          f"({summary}; additional spend cap ${effective_cap:.2f} is added to what is still unspent; "
          f"requested cap ${cap:.2f}).{note} "
          f"Automatic release only happens while the owning Astrid host is running."
          + (" WARNING: the deadline moved earlier; check `astrid machines`." if shortened else ""))
    return 0


def _duration_text(seconds: float) -> str:
    seconds = int(round(seconds))
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _claim(*, gpu_types: list[str], datacenter: str | None, max_usd: float, max_hourly_usd: float | None,
           for_duration: str | None, capacity_timeout: str | None, wait_for_capacity: bool,
           consent_scopes: list[str], as_json: bool, claim: Callable[..., Any] | None,
           describe: Callable[..., Any] | None, input_fn: Callable[[str], str],
           deadline: str | None = None) -> int:
    """Disclose one saved-storage policy, then submit fresh per-claim authority."""
    if "paid" not in consent_scopes and (as_json or not sys.stdin.isatty()):
        message = "claim requires paid consent; review the policy and pass --consent paid"
        print(json.dumps({"ok": False, "error": message}) if as_json else message)
        return 2

    from astrid.packs.runpod.target_selection import PaidRunConsent, RunPodPreferences, _number
    from astrid.sdk.generation import GenerationFacade

    try:
        cap = _number(max_usd, "USD cap")
        placement = cli_shared._gpu_placement("runpod", gpu_types, argparse.ArgumentParser(prog="astrid machines claim"))
        timeout = _duration_seconds(capacity_timeout) if capacity_timeout else None
        if describe is None or claim is None:
            from astrid.sdk import AstridClient
            # Claim is served only by a running host; it must not launch a replacement.
            with AstridClient.open_from_launcher(start_pack_host=False) as client:
                facade = GenerationFacade()
                return _claim(gpu_types=gpu_types, datacenter=datacenter, max_usd=cap, max_hourly_usd=max_hourly_usd,
                              for_duration=for_duration, capacity_timeout=capacity_timeout,
                              wait_for_capacity=wait_for_capacity, consent_scopes=consent_scopes,
                              as_json=as_json, input_fn=input_fn, deadline=deadline,
                              describe=lambda **kwargs: facade.describe(client=client, **kwargs),
                              claim=lambda **kwargs: facade.claim(client=client, **kwargs))
        _assert_release_storage_reserve()
        description = describe(placement=placement, max_hourly_usd=max_hourly_usd, fresh_claim=True, datacenter=datacenter)
        waiting = description["waiting_policy"]
        preferences = RunPodPreferences.from_mapping(waiting["preferences"])
        ceiling = max_hourly_usd
        if ceiling is None:
            ceiling = (description.get("offer") or {}).get("hourly_usd")
            if ceiling is None:
                raise ValueError(
                    "no current hourly quote: add --max-hourly-usd with the most you will pay per hour "
                    "while waiting for capacity, for example "
                    f"`astrid machines claim --max-usd {cap:g} --max-hourly-usd 1.5`")
        ceiling = _number(ceiling, "hourly USD ceiling")
        seconds = _duration_seconds(for_duration) if for_duration else float(preferences.idle_timeout_seconds)
        if seconds <= 0:
            seconds = 1800.0
        if cap < seconds * ceiling / 3600:
            seconds = cap / ceiling * 3600
        if wait_for_capacity and timeout is None:
            # A claim never waits for stock longer than it would keep the machine.
            timeout = seconds
        from astrid.packs.runpod.target_selection import policy_consent_digest
        consent = PaidRunConsent(
            invocation_id=f"astrid-machines-claim-{uuid.uuid4().hex}", offer_digest=None,
            max_usd=cap, deadline=deadline, consent=("paid",), preparation_seconds=0,
            execution_seconds=0, idle_seconds=seconds,
            policy_digest=policy_consent_digest(preferences, ceiling), max_hourly_usd=ceiling,
            capacity_timeout_seconds=timeout, wait_for_capacity=wait_for_capacity)
        consent.validate_authority(preferences, datetime.now(timezone.utc))
        policy = {"preferences": preferences.as_mapping(), "max_usd": cap,
                  "max_hourly_usd": ceiling, "retention_seconds": seconds,
                  "capacity_timeout_seconds": timeout, "wait_for_capacity": wait_for_capacity,
                  "deadline": deadline}
        print("RunPod claim policy: " + json.dumps(policy, sort_keys=True) +
              ". Capacity polling creates no new pod charges. Automatic release only happens while the owning Astrid host is running.",
              file=sys.stderr)
        if "paid" not in consent_scopes:
            if input_fn("Claim this paid machine? [y/N]: ").strip().lower() not in {"y", "yes"}:
                raise ValueError("claim cancelled; paid consent was not given")
        _assert_release_storage_reserve()
        result = claim(consent=consent, requested_idle_seconds=seconds, placement=placement, datacenter=datacenter, wait=True)
        if not bool(getattr(result, "ok", True)):
            raise RuntimeError(str(getattr(result, "error", None)))
        raw = getattr(result, "raw_result", {})
        payload = raw.get("result", {}) if isinstance(raw, dict) else {}
        payload = payload.get("payload", payload) if isinstance(payload, dict) else {}
        target = payload.get("target_operation", {}) if isinstance(payload, dict) else {}
        machine_id = target.get("pod_id")
        machine = next((row for row in _leases() if row.get("id") == machine_id), None)
        if machine is None or machine.get("release_at") is None:
            raise TimeoutError("host returned no confirmed machine release time")
        print(json.dumps({"ok": True, "machine": machine, "policy": policy}, sort_keys=True) if as_json else
              f"claimed {machine_id}; stops at {cli_shared._when(machine['release_at'])} UTC unless extended"
              + _extend_limit(machine)
              + f" (spend cap ${cap:.2f}; hourly ceiling ${ceiling:.2f}). "
              "Automatic release only happens while the owning Astrid host is running."
              + (" " + _HOST_ONLY_WARNING.format(id=machine_id) if machine.get("self_stop") is False else ""))
        return 0
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}) if as_json else str(exc))
        return 2
    except Exception as exc:  # noqa: BLE001 - report uncertain paid claim outcomes
        if "capacity timeout passed" in str(exc):
            # A definite outcome: the wait ended with no pod created.
            waited = _duration_text(timeout) if timeout else "the capacity timeout"
            message = (f"no machine came into stock within {waited}; nothing was rented. Retry later, "
                       "choose another GPU with --gpu, or wait longer with --capacity-timeout <duration>")
            print(json.dumps({"ok": False, "error": message, "unknown": False}) if as_json else message)
            return 1
        unknown = isinstance(exc, TimeoutError) or "timeout" in str(exc).lower() or "timed out" in str(exc).lower()
        message = (f"claim result is unknown; check `astrid machines` before retrying ({exc})" if unknown else
                   f"claim failed: {exc}; check `astrid machines` before retrying")
        print(json.dumps({"ok": False, "error": message, "unknown": unknown}) if as_json else message)
        return 1


def _setup_show(*, as_json: bool, location: Callable[[], dict[str, Any]] | None = None) -> int:
    """Show non-secret RunPod settings and the Runtime app-state location."""
    from astrid.core.generation import settings
    from astrid.sdk.storage_root import resolve_runtime_data_root

    raw = settings.machine_policy("runpod") or {}
    allowed = {"provider_account_ref", "gpu_types", "image", "volume", "datacenter_id",
               "idle_timeout_seconds", "credential_ref", "budget_cap_usd"}
    preferences = {key: value for key, value in raw.items() if key in allowed} if isinstance(raw, dict) else {}
    if location is None:
        def location():
            root = resolve_runtime_data_root().expanduser().resolve()
            realm = None
            try:
                catalog = json.loads((root / "runtime" / "catalog.json").read_text(encoding="utf-8"))
                if isinstance(catalog, dict):
                    realm = catalog.get("selected_realm_id")
            except (OSError, ValueError, TypeError):
                pass
            return {"data_root": str(root), "realm": realm}
    store = {"document": "user/generation", **location()}
    payload = {"preferences": preferences, "runtime_user_app_state": store}
    print(json.dumps(payload, sort_keys=True, indent=2, default=str) if as_json else
          "RunPod machine preferences:\n" + json.dumps(preferences, sort_keys=True, indent=2, default=str)
          + "\nRuntime user app-state: " + store["document"]
          + "; data root=" + str(store.get("data_root"))
          + "; realm=" + str(store.get("realm") or "not selected"))
    return 0


def _setup(*, volume: str | None, datacenter: str | None, gpu_types: list[str], budget_usd: float | None,
           image: str | None,
           as_json: bool, setup: Callable[..., Any] | None = None,
           volumes: Callable[[], list[dict[str, Any]]] | None = None,
           datacenters: Callable[[], list[str]] | None = None,
           offered_gpus: Callable[[str | None, bool], list[str]] | None = None,
           input_fn: Callable[[str], str] = input) -> int:
    """Save RunPod setup through runpod.setup; inventory is read-only."""
    from astrid.core.generation import settings
    from astrid.packs.runpod.target_selection import (
        DEFAULT_RUNPOD_WORKER_IMAGE,
        RunPodPreferences,
        RunPodSetupRequiredError,
    )

    saved = settings.machine_policy("runpod") or {}
    if not isinstance(saved, dict):
        saved = {}
    credential_ref = saved.get("credential_ref") or "env:RUNPOD_API_KEY"
    if not isinstance(credential_ref, str) or not credential_ref.startswith("env:"):
        message = "saved RunPod credential reference is invalid; configure it with `astrid credential set runpod`"
        print(json.dumps({"ok": False, "error": message}) if as_json else message)
        return 2
    image_value = image or saved.get("image") or DEFAULT_RUNPOD_WORKER_IMAGE

    if (volumes is None or offered_gpus is None or
            (not as_json and volume is None and datacenter is None and datacenters is None)):
        from astrid.core.util.credentials_scope import CredentialsScope
        from astrid.packs.runpod import adapter
        from astrid.packs.runpod.worker_owner import _run_sync

        credential_name = credential_ref.removeprefix("env:")
        try:
            api_key = CredentialsScope.resolve_local("runpod", env_var=credential_name).value
            if not api_key:
                raise ValueError
        except Exception:  # noqa: BLE001 - report credential failures without exposing details
            message = "RunPod credential is missing; run `astrid credential set runpod`"
            print(json.dumps({"ok": False, "error": message}) if as_json else message)
            return 2
        volumes = volumes or (lambda: _run_sync(adapter.setup_volumes(api_key)))
        if not as_json and volume is None and datacenter is None:
            datacenters = datacenters or (lambda: _run_sync(adapter.setup_datacenters(api_key)))
        offered_gpus = offered_gpus or (lambda dc, has_volume: _run_sync(adapter.setup_gpu_types(
            api_key, datacenter_id=dc, require_network_volume=has_volume)))

    def inventory(call, *args):
        # Provider failures may include credentials in their exception text.
        try:
            return call(*args)
        except Exception:  # noqa: BLE001 - report inventory failures without exposing credentials
            raise RuntimeError("RunPod inventory failed") from None

    try:
        account_volumes = inventory(volumes)
        selected_volume = None
        requested_volume = volume
        if requested_volume is None and as_json:
            stored_volume = saved.get("volume")
            requested_volume = stored_volume.get("id") if isinstance(stored_volume, dict) else None
        if requested_volume is not None:
            selected_volume = next((row for row in account_volumes
                                    if row.get("id") == requested_volume or row.get("name") == requested_volume), None)
            if selected_volume is None:
                raise ValueError(f"RunPod volume {requested_volume!r} was not found; check `astrid machines setup`")
        elif not as_json:
            print("Network volumes (choose an ID/name, or press Enter for ephemeral disk):")
            for row in account_volumes:
                print(f"  {row.get('id')}  {row.get('name')}  {row.get('dataCenterId')}")
            selected = input_fn("Volume [ephemeral]: ").strip()
            if selected:
                selected_volume = next((row for row in account_volumes
                                        if row.get("id") == selected or row.get("name") == selected), None)
                if selected_volume is None:
                    raise ValueError(f"RunPod volume {selected!r} was not found; retry `astrid machines setup`")
        volume_datacenter = (selected_volume or {}).get("dataCenterId")
        requested_datacenter = None if datacenter is not None and datacenter.lower() == "any" else datacenter
        if datacenter is None and as_json:
            requested_datacenter = saved.get("datacenter_id")
        if selected_volume is not None:
            if requested_datacenter is not None and requested_datacenter != volume_datacenter:
                raise ValueError("the selected network volume is fixed to a different datacenter")
            datacenter = volume_datacenter
        else:
            if datacenter is None and not as_json:
                choices = list(dict.fromkeys(inventory(datacenters)))
                print("Datacenters (enter an ID, or press Enter for any):")
                print("  any" + (("  " + "  ".join(choices)) if choices else ""))
                selected = input_fn("Datacenter [any]: ").strip()
                requested_datacenter = None if not selected or selected.lower() == "any" else selected
                if requested_datacenter is not None and requested_datacenter not in choices:
                    raise ValueError(f"RunPod datacenter {requested_datacenter!r} was not found; retry `astrid machines setup`")
            datacenter = requested_datacenter
        candidates = inventory(offered_gpus, datacenter, selected_volume is not None)
        chosen = list(gpu_types or saved.get("gpu_types") or ())
        if not candidates and chosen and datacenter:
            raise ValueError(f"GPU type {chosen[0]!r} is not offered in datacenter {datacenter!r}")
        if not candidates:
            raise ValueError("RunPod GPU offerings could not be confirmed; preferences were not saved")
        if not chosen and not as_json:
            print("GPU types offered there (enter a comma-separated ordered list):")
            print("  " + ", ".join(candidates))
            chosen = [part.strip() for part in input_fn("GPU types: ").split(",") if part.strip()]
        if not chosen:
            raise RunPodSetupRequiredError(("gpu_types",))
        invalid_gpu = next((gpu for gpu in chosen if gpu not in candidates), None)
        if invalid_gpu is not None:
            if datacenter:
                raise ValueError(f"GPU type {invalid_gpu!r} is not offered in datacenter {datacenter!r}")
            raise ValueError(f"GPU type {invalid_gpu!r} was not found in the RunPod GPU catalog")
        budget = budget_usd if budget_usd is not None else saved.get("budget_cap_usd")
        if budget is None and not as_json:
            budget = float(input_fn("Maximum paid-run budget (USD): ").strip())
        if type(budget) not in (int, float) or not math.isfinite(float(budget)) or float(budget) <= 0:
            raise RunPodSetupRequiredError(("budget_cap_usd",))
        policy = dict(saved)
        policy["provider_account_ref"] = saved.get("provider_account_ref") or credential_ref
        policy["image"] = image_value
        policy["credential_ref"] = credential_ref
        policy.update({"gpu_types": chosen, "budget_cap_usd": float(budget),
                       "datacenter_id": datacenter})
        if selected_volume is None:
            policy.pop("volume", None)
        else:
            policy["volume"] = {"id": selected_volume["id"], "name": selected_volume["name"],
                                "size_gb": selected_volume.get("size_gb", selected_volume.get("size")),
                                "mount_path": saved.get("volume", {}).get("mount_path", "/workspace")}
        validated = RunPodPreferences.from_mapping(policy).as_mapping()
        try:
            if setup is None:
                import json as _json

                from astrid.sdk import AstridClient

                with AstridClient.open_from_launcher() as client:
                    result = client.invoke_result("runpod.setup", kind="action", project=None,
                                                  inputs={"placement_policy": _json.dumps(
                                                      {"kind": "runpod", "engine": "comfyui",
                                                       "preferences": validated}, sort_keys=True)},
                                                  wait=True, read_managed_outputs=False)
            else:
                result = setup(validated)
        except Exception:  # noqa: BLE001 - report setup failures without exposing provider details
            # Invocation exceptions can contain credential/provider details. Keep
            # the user-facing failure fixed and sanitized; action result codes
            # below are safe to report when the Runtime returns one.
            result = type("SetupFailure", (), {
                "ok": False,
                "error": {"code": "runpod_setup_invocation_failed"},
            })()
        ok = bool(getattr(result, "ok", True))
        payload = {"ok": ok, "preferences": validated}
        if not ok:
            payload["error"] = _setup_failure(getattr(result, "error", None))
        print(json.dumps(payload, sort_keys=True, default=str) if as_json else
              (f"Saved RunPod machine policy: GPUs {', '.join(chosen)}; datacenter {datacenter or 'any'}; "
               f"budget ${float(budget):.2f}/run; volume {selected_volume.get('name') if selected_volume else 'ephemeral disk'}. "
               + (f"{', '.join(gpu for gpu in chosen if gpu in getattr(candidates, 'stock_missing', ()))} "
                  f"is not in stock in {datacenter} right now; a paid run will wait for capacity. "
                  if datacenter and any(gpu in getattr(candidates, 'stock_missing', ()) for gpu in chosen) else "")
               + ("RunPod returned no datacenter GPU availability rows; using the global catalog as a fallback. "
                  if getattr(candidates, "availability_fallback", False) else "")
               + "No machine was claimed; each paid run still needs consent."
               if ok else f"RunPod setup failed ({payload['error']['code']}): {payload['error']['message']}"))
        return 0 if ok else 1
    except (ValueError, RunPodSetupRequiredError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}) if as_json else str(exc))
        return 2
    except Exception:  # noqa: BLE001 - report setup failures without exposing account details
        message = "RunPod setup could not confirm account inventory or save preferences; check credentials and retry `astrid machines setup`"
        print(json.dumps({"ok": False, "error": message}) if as_json else message)
        return 1


_SETUP_DETAIL_KEYS = ("field", "reason", "error_code", "capability_id", "status", "phase")
_SETUP_DETAIL_VALUE = re.compile(r"[A-Za-z0-9_.:-]{1,80}")


def _setup_failure(error: Any) -> dict[str, Any]:
    """The action's code plus its identifier-like detail fields, never free text.

    The action's message can carry provider bodies or credential material, so it
    is never shown. Allowlisted detail fields whose values are plain identifiers
    (an error code, a field or capability name, a phase) are safe and say where
    the refusal came from.
    """
    from collections.abc import Mapping as _Mapping

    error = error if isinstance(error, _Mapping) else {}
    code = error.get("code")
    if not isinstance(code, str) or not code.strip():
        code = "runpod_setup_failed"
    details = error.get("details")
    safe = ({key: details[key] for key in _SETUP_DETAIL_KEYS
             if isinstance(details.get(key), str) and _SETUP_DETAIL_VALUE.fullmatch(details[key])}
            if isinstance(details, _Mapping) else {})
    where = "".join(f" {key}={value}" for key, value in safe.items())
    failure: dict[str, Any] = {"code": code, "message": (
        "RunPod preferences were not saved" + (f" ({where.strip()})" if where else "")
        + "; check the error code and retry `astrid machines setup`.")}
    if safe:
        failure["details"] = safe
    return failure


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="astrid machines", description="Rented generation machines. Automatic release only happens while the owning Astrid host is running.")
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command")
    status = sub.add_parser("status", help="List live and recently ended machines (the same as plain `astrid machines`).")
    status.add_argument("--json", action="store_true", dest="status_json")
    stop = sub.add_parser("release", help="Release one live machine.")
    stop.add_argument("machine_id")
    stop.add_argument("--json", action="store_true", dest="release_json")
    extend = sub.add_parser("keep", help="Keep a live machine within a new spend cap.")
    extend.add_argument("machine_id")
    duration = extend.add_mutually_exclusive_group(required=True)
    duration.add_argument("--for", dest="keep_for", metavar="DURATION", help="Keep for up to this duration (for example 30m or 2h), or less if the USD cap runs out.")
    duration.add_argument("--until-release", action="store_true", help="Turn off idle release until you release the machine or the USD cap runs out; the owning host must stay running.")
    extend.add_argument("--max-usd", type=float, required=True, help="Additional USD authorized by this keep; required for both forms.")
    extend.add_argument("--json", action="store_true", dest="keep_json")
    configure = sub.add_parser("setup", help="Choose and save RunPod machine preferences.")
    configure.add_argument("--volume", help="Existing network volume ID or name; interactive setup offers ephemeral disk when omitted.")
    configure.add_argument("--datacenter", help="RunPod datacenter ID, or 'any' for no datacenter restriction.")
    configure.add_argument("--gpu", action="append", dest="gpu_types", default=[], help="Ordered GPU choice; repeat for fallbacks.")
    configure.add_argument("--budget-usd", type=float, help="Maximum paid-run budget in USD.")
    configure.add_argument("--image", help="Override the worker image with a name@sha256:digest pin for this setup.")
    configure.add_argument("--show", action="store_true", help="Show saved preferences and Runtime app-state location.")
    configure.add_argument("--json", action="store_true", dest="setup_json")
    acquire = sub.add_parser("claim", help="Claim a RunPod machine on saved storage with paid consent.")
    acquire.add_argument("--gpu", action="append", dest="gpu_types", default=[], help="Ordered GPU choice; repeat for fallbacks.")
    acquire.add_argument("--datacenter", help="Override the saved datacenter for this claim; a saved volume must remain in its datacenter.")
    acquire.add_argument("--max-usd", type=float, required=True, help="Maximum initial machine spend in USD.")
    acquire.add_argument("--deadline", help="Additional hard paid limit as an absolute UTC timestamp.")
    acquire.add_argument("--max-hourly-usd", type=float, help="Hourly ceiling for waiting; defaults to the current quoted rate.")
    acquire.add_argument("--for", dest="claim_for", metavar="DURATION", help="Initial idle retention, capped by the spend limit; defaults to saved idle retention or 30m.")
    capacity = acquire.add_mutually_exclusive_group()
    capacity.add_argument("--capacity-timeout", metavar="DURATION", help="Stop waiting for stock after this duration; default: the claim's --for retention.")
    capacity.add_argument("--no-wait-for-capacity", action="store_true", help="Make one capacity observation and at most one create attempt.")
    acquire.add_argument("--consent", action="append", choices=("paid",), default=[], help="Approve the displayed paid claim policy without prompting.")
    acquire.add_argument("--json", action="store_true", dest="claim_json")
    return parser


def main(argv: Sequence[str] | None = None, *, release: Callable[[], Any] | None = None,
         keep: Callable[..., Any] | None = None, setup: Callable[..., Any] | None = None,
         claim: Callable[..., Any] | None = None, describe: Callable[..., Any] | None = None,
         volumes: Callable[[], list[dict[str, Any]]] | None = None,
         datacenters: Callable[[], list[str]] | None = None,
         offered_gpus: Callable[[str | None, bool], list[str]] | None = None,
         show_location: Callable[[], dict[str, Any]] | None = None,
         input_fn: Callable[[str], str] = input) -> int:
    parsed = _parser().parse_args(list(argv or ()))
    as_json = parsed.json or bool(getattr(parsed, "release_json", False)) or bool(getattr(parsed, "status_json", False))
    if parsed.command == "release":
        return _release(parsed.machine_id, as_json=as_json, release=release)
    if parsed.command == "keep":
        return _keep(parsed.machine_id, for_duration=parsed.keep_for,
                     until_release=parsed.until_release, max_usd=parsed.max_usd,
                     as_json=as_json or parsed.keep_json, keep=keep)
    if parsed.command == "claim":
        return _claim(gpu_types=parsed.gpu_types, datacenter=parsed.datacenter, max_usd=parsed.max_usd,
                      max_hourly_usd=parsed.max_hourly_usd, for_duration=parsed.claim_for,
                      capacity_timeout=parsed.capacity_timeout, wait_for_capacity=not parsed.no_wait_for_capacity,
                      consent_scopes=parsed.consent, as_json=as_json or parsed.claim_json, deadline=parsed.deadline,
                      claim=claim, describe=describe, input_fn=input_fn)
    if parsed.command == "setup":
        if parsed.show:
            return _setup_show(as_json=as_json or parsed.setup_json, location=show_location)
        return _setup(volume=parsed.volume, datacenter=parsed.datacenter, gpu_types=parsed.gpu_types,
                      budget_usd=parsed.budget_usd, image=parsed.image,
                      as_json=as_json or parsed.setup_json,
                      setup=setup, volumes=volumes, datacenters=datacenters,
                      offered_gpus=offered_gpus, input_fn=input_fn)
    rows = _leases()
    print(json.dumps(rows, sort_keys=True, indent=2) if as_json else render(rows))
    return 0


__all__ = ["main", "render"]

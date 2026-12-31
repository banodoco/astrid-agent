"""Read-only readiness checks for generation backends.

The public generation facade performs these checks before handing work to the
kernel. Structural checks inspect local installation state; target selection
may probe one selected loopback endpoint. Neither starts ComfyUI, imports the
optional VibeComfy stack, creates staging directories, or writes target config.

Astrid's local adapter uses VibeComfy to start a managed ComfyUI server for a
one-shot run.  Therefore a live server endpoint is *not* a prerequisite for
the managed path and an offline endpoint must not be reported as an
unsupported installation.  Endpoint reachability belongs to the runtime
startup error, after admission, when the installation is otherwise ready.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol, Sequence, TYPE_CHECKING

if TYPE_CHECKING:
    from astrid.packs.runpod.prepared_task import PreparedWorkerSelection


@dataclass(frozen=True)
class PreparedRunPodGeneration:
    """R03/F07 handoff; endpoint custody stays with the retained host owner.

    A URL is never a handoff.
    """
    selection: PreparedWorkerSelection
    selection_path: str
    owner_tick: Callable[[Mapping[str, Any]], None]


class RunPodGenerationOwner(Protocol):
    """Typed fake boundary pending R04 and F05/F06/F07 publication.

    validation_target is read-only and must not claim/install. prepare checks
    a fresh offer/rate/consent and compatibility before beginning warm custody.
    monitor/retain own activation, timers, recovery and exact endpoint checkout.
    release dispatches runpod-release:<operation_id>; paid expiry cancels/fences
    the active task before release_prepared_worker(resume=True). Admission is
    never release proof: P1 quiescence + GET404 + list absence are required.

    """
    def validation_target(self) -> Any: ...
    def prepare(self, *, workflow: Any, inputs: Mapping[str, Any],
                consent: tuple[str, ...], max_usd: float, deadline: str) -> PreparedRunPodGeneration: ...
    def describe(self) -> Mapping[str, Any]: ...
    def release(self, *, wait: bool) -> Any: ...
    def retain(self, task: Mapping[str, Any], monitor: Callable[..., None]) -> None: ...


def runpod_generation_owner(client: Any) -> RunPodGenerationOwner:
    owner = getattr(client, 'runpod_generation_owner', None)
    if owner is None:
        raise generation_error(ValueError('RunPod host owner is unavailable; R04/F05/F06/F07 publication is required'),
                               code='missing_dependency', details={'field': 'target'})
    return owner


def call_runpod_owner(method: Callable[..., Any], /, **kwargs: Any) -> Any:
    """Project new host-boundary failures without changing older SDK errors."""
    from astrid.sdk.exceptions import AstridSDKError
    try:
        return method(**kwargs)
    except (AstridError, AstridSDKError):
        raise
    except (ValueError, RuntimeError, OSError) as exc:
        raise generation_error(exc) from exc

from astrid.core.contracts.errors import AstridError
from astrid.core.generation.interfaces import ReadinessEnvelope, ReadinessFix, ReadinessIssue


_CORE_CODES = {
    'COMFY_TARGET_UNAVAILABLE': 'target_unreachable',
    'COMFY_TARGET_INVALID': 'input_rejected',
    'COMFY_TARGET_UNSUPPORTED': 'missing_dependency',
    'COMFY_TARGET_NOT_READY': 'engine_not_found',
    'COMFY_TARGET_NO_MODEL': 'missing_dependency',
    'engine_not_installed': 'engine_not_found',
    'comfyui.missing_node': 'missing_dependency',
    'comfyui.models_missing': 'missing_dependency',
}


# Readiness ladder

LADDER_RUNGS = ("installed", "reachable", "identified", "compatible",
                "computes", "workflow_ready", "delivered")
LADDER_OWNERS = {
    "installed": "existing-install",
    "reachable": "existing-install",
    "identified": "existing-install",
    "compatible": "existing-install",
    "computes": "environment",
    "workflow_ready": "workflow",
    "delivered": "delivery",
}
LADDER_THROUGH = LADDER_RUNGS[:6]
LADDER_ISSUE_CODES = {
    "installed": "target_not_installed",
    "reachable": "target_unreachable",
    "identified": "target_not_identified",
    "compatible": "target_incompatible",
    "computes": "target_not_computing",
    "workflow_ready": "workflow_not_ready",
}


def new_ladder(through):
    """Readiness ladder.

    Seven ordered rungs: installed, reachable, identified, compatible, computes,
    workflow_ready, delivered. Each rung is observed, failed or unchecked; its
    owner supplies the observation or reason. Through is the last rung this
    answer owns (never delivered). Ready requires positive observations through
    that rung. The first non-observed rung blocks with one next action: a person
    step (optionally followed by an Astrid recheck) or an agent command. No
    timestamps or durations are added. Without a ladder the envelope is unchanged.
    Delivery evidence belongs to the result path.

    Pinned tests owed to later packets: `tests/packs/test_vibecomfy_local.py::test_scan_reports_pinokio_when_no_script_is_running` and `::test_scan_continues_when_pinokio_is_absent` compare the whole scan response and gain `"installations": []` (R16-P93-06). No other pinned test changes: envelopes without a ladder are unchanged, and the tests that call `generate targets` (`test_workflow_input_a01.py`, `test_settings_set_placement.py`, `test_generation_readiness_fields.py`) assert only `target` and `placement`.
    """
    if through not in LADDER_THROUGH:
        raise ValueError("invalid readiness ladder through")
    return {"through": through, "rungs": [
        {"rung": rung, "owner": LADDER_OWNERS[rung], "state": "unchecked",
         "observation": None, "reason": None, "message": None}
        for rung in LADDER_RUNGS
    ], "stopped_at": None}


def _validate_rung_state(state, observation, reason, message):
    if state not in ("observed", "failed", "unchecked"):
        raise ValueError("invalid readiness rung state")
    if (observation is not None and not isinstance(observation, dict)
            or state == "observed" and not isinstance(observation, dict)):
        raise ValueError("an observed rung needs an observation object")
    if (reason is not None and not isinstance(reason, str)
            or state == "failed" and (not isinstance(reason, str) or not reason.strip())):
        raise ValueError("a failed rung needs a nonempty reason")
    if message is not None and not isinstance(message, str):
        raise ValueError("readiness rung message must be a string")


def _validate_ladder(ladder):
    if not isinstance(ladder, dict) or ladder.get("through") not in LADDER_THROUGH:
        raise ValueError("invalid readiness ladder through")
    rungs = ladder.get("rungs")
    if not isinstance(rungs, list) or len(rungs) != len(LADDER_RUNGS):
        raise ValueError("readiness ladder needs all seven ordered rungs")
    for name, item in zip(LADDER_RUNGS, rungs):
        if (not isinstance(item, dict)
                or set(item) != {"rung", "owner", "state", "observation", "reason", "message"}
                or item["rung"] != name or item["owner"] != LADDER_OWNERS[name]):
            raise ValueError("invalid readiness ladder rung or owner")
        _validate_rung_state(item["state"], item["observation"], item["reason"], item["message"])


def with_rung(ladder, rung, state, *, observation=None, reason=None, message=None):
    """Return a separate ladder with precisely one rung's evidence replaced."""
    from copy import deepcopy

    _validate_ladder(ladder)
    if rung not in LADDER_RUNGS:
        raise ValueError("unknown readiness rung")
    _validate_rung_state(state, observation, reason, message)
    result = deepcopy(ladder)
    result["rungs"][LADDER_RUNGS.index(rung)] = {
        "rung": rung, "owner": LADDER_OWNERS[rung], "state": state,
        "observation": deepcopy(observation), "reason": reason, "message": message,
    }
    return result


def ladder_stop(ladder):
    """Return the first missing observation in this answer's owned prefix."""
    _validate_ladder(ladder)
    return next((item for item in ladder["rungs"][:LADDER_RUNGS.index(ladder["through"]) + 1]
                 if item["state"] != "observed"), None)


def make_next_action(who, step, *, argv=None, then_argv=None, alternative=None, choices=None,
                     requires_consent=None):
    """Describe exactly one action, not an implicit sequence of repairs."""
    from copy import deepcopy

    def command(value):
        if (not isinstance(value, (list, tuple)) or not value
                or not all(isinstance(word, str) and word.strip() for word in value)):
            raise ValueError("readiness action command must be a nonempty string array")
        return list(value)

    if not isinstance(step, str) or not step.strip():
        raise ValueError("readiness action needs a step")
    if who == "person" and argv is None:
        then_argv = command(then_argv) if then_argv is not None else None
    elif who == "agent" and then_argv is None:
        argv = command(argv)
    else:
        raise ValueError("readiness action must be one person step or agent command")
    action = {"who": who, "step": step, "argv": argv, "then_argv": then_argv,
              "alternative": deepcopy(alternative), "choices": deepcopy(choices)}
    if requires_consent is not None:
        if (requires_consent != "attach_existing" or who != "agent"
                or len(argv) != 6 or argv[:5] != ["astrid", "generate", "settings", "set", "placement"]):
            raise ValueError("attach consent belongs only to the explicit placement command")
        from .targets import normalize_target
        normalize_target({"endpoint": argv[-1]})
        action["requires_consent"] = requires_consent
    return action


# Observations of the human-owned existing-install prefix.

LADDER_REASONS = {
    "files_missing": "installed",
    "not_answering": "reachable",
    "access_denied": "reachable",
    "installation_access_denied": "installed",
    "not_comfyui": "identified",
    "api_unsupported": "compatible",
    "stale_registration": "installed",
    "closed": "reachable",
    "not_this_install": "identified",
    "cannot_tell_which_install": "identified",
    "several_installs": "identified",
    "not_supported_here": "installed",
    "no_install_found": "installed",
    "discovery_incomplete": "installed",
    "timeout": "reachable",
}

LADDER_TEXT = {
    "files_missing": {
        "message": "The recorded ComfyUI folder is missing.",
        "step": "Tell me the address of the ComfyUI you want to use.",
        "who": "person",
    },
    "not_answering": {
        "message": "ComfyUI is not answering at {url}.",
        "step": "Start your ComfyUI at {url}, then I will check again.",
        "who": "person",
    },
    "access_denied": {
        "message": "Access to {url} was denied.",
        "step": "I'll retry the same check through the normal permission request.",
        "who": "agent",
    },
    "installation_access_denied": {
        "message": "Access to ComfyUI Desktop's registration or files was denied. I could not verify the installation.",
        "step": "I'll retry the installation check through the normal permission request.",
        "who": "agent",
    },
    "not_comfyui": {
        "message": "Something that is not ComfyUI answers at {url}.",
        "step": "Tell me the address of the ComfyUI you want to use.",
        "who": "person",
    },
    "api_unsupported": {
        "message": "The ComfyUI at {url} does not offer the API Astrid needs.",
        "step": "Update that ComfyUI, then ask me to check again.",
        "who": "person",
    },
    "stale_registration": {
        "message": "Your ComfyUI Desktop registration points to missing files.",
        "step": "Reinstall ComfyUI Desktop without deleting your existing files, then I will check again.",
        "who": "person",
    },
    "closed": {
        "message": "I found your ComfyUI Desktop. It is closed at {url}.",
        "step": "Open ComfyUI Desktop yourself, then I will check the same address again.",
        "who": "person",
    },
    "not_this_install": {
        "message": "The service answering at {url} does not match your registered ComfyUI Desktop.",
        "step": "Tell me the address of the ComfyUI you want to use.",
        "who": "person",
    },
    "cannot_tell_which_install": {
        "message": "I cannot tell which ComfyUI installation is answering at {url}.",
        "step": "Tell me which ComfyUI you want to use.",
        "who": "person",
    },
    "several_installs": {
        "message": "I found more than one ComfyUI.",
        "step": "Which one should I use?",
        "who": "person",
    },
    "not_supported_here": {
        "message": "Astrid can only discover ComfyUI Desktop installations on Windows.",
        "step": "Choose the address of a running ComfyUI Portable, Git or Pinokio copy.",
        "who": "person",
    },
    "no_install_found": {
        "message": "The completed local check found no registered Desktop or answering ComfyUI.",
        "step": "Tell me an existing ComfyUI address if you have one.",
        "who": "person",
    },
    "discovery_incomplete": {
        "message": "The local check is incomplete. I cannot tell whether ComfyUI is installed.",
        "step": "Tell me the exact ComfyUI address if you know it, then I will check again.",
        "who": "person",
    },
    "timeout": {
        "message": "The check at {url} timed out. That does not mean ComfyUI is missing.",
        "step": "Check that the endpoint is responding, then ask me to retry.",
        "who": "person",
    },
    "running_desktop": {
        "message": "I found your running ComfyUI Desktop and its API is compatible. Compute, workflow and delivery have not been checked.",
    },
}


def _comfy_get_json(url, path):
    """Read one bounded JSON observation from this exact attached endpoint."""
    from .backends.comfy_target import MAX_JSON_BYTES, ComfyTarget, ComfyTargetClient

    client = ComfyTargetClient(ComfyTarget(url, "attached"))
    if path == "/object_info":
        return client.request_json(path, timeout=5.0, response_limit=MAX_JSON_BYTES)
    return client.request_json(path, timeout=1.0)


def _failure_kind(exc):
    """Classify a bounded exception graph without leaking transport details."""
    def attr(item, name):
        try:
            return getattr(item, name, None)
        except Exception:  # noqa: BLE001 - classification must not raise
            return None

    pending = [(exc, 0)]
    seen = set()
    denied = False
    timed_out = False
    while pending:
        item, depth = pending.pop(0)
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(attr(item, "code"), int):
            return "answered_not_comfyui"
        if isinstance(item, PermissionError):
            denied = True
        if isinstance(item, TimeoutError):
            timed_out = True
        if depth < 6:
            pending.extend((attr(item, name), depth + 1) for name in ("__cause__", "reason"))
    return "access_denied" if denied else "timeout" if timed_out else "not_answering"


def _connection_refused(exc):
    """A positively observed refused connection, not a timeout or unknown error."""
    pending = [exc]
    seen = set()
    refused = False
    while pending and len(seen) < 16:
        item = pending.pop()
        if not isinstance(item, BaseException) or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, (TimeoutError, PermissionError)) or isinstance(getattr(item, "code", None), int):
            return False
        if isinstance(item, ConnectionRefusedError):
            refused = True
        pending.extend((getattr(item, "reason", None), item.__cause__))
    return refused


def _platform():
    import sys
    return sys.platform


def _stop_existing(ladder, rung, reason, url, *, state="failed", message=None):
    result = with_rung(ladder, rung, state, reason=reason,
                       message=message if message is not None else LADDER_TEXT[reason]["message"].format(url=url))
    for later in LADDER_RUNGS[LADDER_RUNGS.index(rung) + 1:]:
        result = with_rung(result, later, "unchecked", reason="not_reached")
    return result


def _compatible_rung(ladder, url, probe, version):
    try:
        schema = probe(url, "/object_info")
    except Exception:  # noqa: BLE001 - unverified API is not compatible
        return _stop_existing(ladder, "compatible", "api_unsupported", url)
    if not isinstance(schema, dict) or not schema:
        return _stop_existing(ladder, "compatible", "api_unsupported", url)
    return with_rung(ladder, "compatible", "observed", observation={
        "comfyui_version": version if isinstance(version, str) else None,
    })


def _observe_desktop_rungs(installation, url, probe):
    ladder = new_ladder("compatible")
    state = installation["state"]
    files = installation["files"]
    responder = installation["responder"]
    if state == "stale":
        return _stop_existing(ladder, "installed", "stale_registration", url)
    # B distinguishes registration/config/stat denial (no responder
    # observation) from denied responder access after both files were found.
    # A false file flag on a denied observation is not proof of absence.
    if state == "denied":
        recorded = installation["recorded"]
        files_verified = all(
            files.get(field) is True
            and isinstance(recorded.get(field), str) and recorded[field].strip()
            for field in ("executable", "data_dir")
        )
        if not files_verified or responder.get("kind") != "denied":
            return _stop_existing(ladder, "installed", "installation_access_denied",
                                  url, state="unchecked")
    # Only responder denial with positively observed files can advance past
    # installed. Preserve the supplied evidence; never guess paths.
    ladder = with_rung(ladder, "installed", "observed", observation={
        "layout": "desktop", "files": files,
    })
    if state == "closed":
        return _stop_existing(ladder, "reachable", "closed", url)
    if state == "denied":
        return _stop_existing(ladder, "reachable", "access_denied", url)
    if state == "ambiguous" and responder["kind"] == "inconclusive":
        # The registered files were verified; only the responder check is
        # incomplete. Keep the existing unidentified-target save guard.
        return _stop_existing(
            ladder, "reachable", "discovery_incomplete", url, state="unchecked",
            message="I found your ComfyUI Desktop files, but the responder check was inconclusive. "
                    "I cannot tell whether Desktop is running.",
        )
    if state == "ambiguous" and responder["kind"] not in ("comfyui", "other"):
        # Incomplete registry/config with no responder is not reachable.
        return _stop_existing(new_ladder("compatible"), "installed",
                              "discovery_incomplete", url, state="unchecked")
    ladder = with_rung(ladder, "reachable", "observed", observation={"endpoint": url})
    if state == "wrong_responder":
        reason = "not_comfyui" if responder["kind"] == "other" else "not_this_install"
        return _stop_existing(ladder, "identified", reason, url)
    if state != "running" or responder.get("matches_install") is not True or not all(files.values()):
        return _stop_existing(ladder, "identified", "cannot_tell_which_install", url)
    ladder = with_rung(ladder, "identified", "observed", observation={
        "tied_to_install": True, "by": "data_dir",
    })
    # B exposes the Desktop application/registration version, not the
    # ComfyUI responder version. Do not equate those separate identities.
    return _compatible_rung(ladder, url, probe, None)


def observe_target_rungs(record, *, get_json=None, installation=None):
    """Observe the four existing-install rungs without adopting or starting it."""
    from pathlib import Path

    from .targets import TargetRecord

    if not isinstance(record, TargetRecord) or record.owner != "human" or not record.endpoint:
        raise ValueError("existing-install observations require a human-owned endpoint")
    url = record.endpoint
    probe = _comfy_get_json if get_json is None else get_json
    ladder = new_ladder("compatible")
    if record.layout == "desktop" and _platform() != "win32":
        return _stop_existing(ladder, "installed", "not_supported_here", url)
    if installation is not None:
        if installation["endpoint"] != url:
            raise ValueError("Desktop observation does not match the selected endpoint")
        return _observe_desktop_rungs(installation, url, probe)
    if record.layout == "desktop":
        return _stop_existing(ladder, "installed", "discovery_incomplete", url, state="unchecked")

    def failed(rung, reason):
        return _stop_existing(ladder, rung, reason, url)

    if record.root is None:
        installed = {"identity": "endpoint_only"}
    else:
        try:
            exists = Path(record.root).is_dir()
        except OSError:
            exists = False
        if not exists:
            return failed("installed", "files_missing")
        installed = {"root_exists": True}
    ladder = with_rung(ladder, "installed", "observed", observation=installed)

    try:
        stats = probe(url, "/system_stats")
    except Exception as exc:  # noqa: BLE001 - injected/transport failures are observations
        reason = _failure_kind(exc)
        if reason != "answered_not_comfyui":
            return failed("reachable", reason)
        stats = None
    ladder = with_rung(ladder, "reachable", "observed", observation={"endpoint": url})

    if not isinstance(stats, dict) or not isinstance(stats.get("system"), dict):
        return failed("identified", "not_comfyui")
    ladder = with_rung(ladder, "identified", "observed", observation={"tied_to_install": False})

    return _compatible_rung(ladder, url, probe, stats["system"].get("comfyui_version"))


def _discovery_failure(url, reason):
    ladder = new_ladder("compatible")
    if reason in ("no_install_found", "discovery_incomplete"):
        return _stop_existing(ladder, "installed", reason, url,
                              state="failed" if reason == "no_install_found" else "unchecked")
    ladder = with_rung(ladder, "installed", "observed", observation={"identity": "endpoint_only"})
    if reason == "not_comfyui":
        ladder = with_rung(ladder, "reachable", "observed", observation={"endpoint": url})
    return _stop_existing(ladder, LADDER_REASONS[reason], reason, url)


def _empty_discovery(scan):
    """Require positive refusal observations before claiming complete absence.

    The existing scan intentionally treats both refusal and timeout as a miss.
    Its optional Pinokio phase can also run out of budget. Recheck those
    boundaries without changing its public servers/errors/Pinokio semantics.
    """
    from astrid.packs.vibecomfy import local

    from .desktop_install import DESKTOP_CANDIDATE_PORTS

    default = "http://127.0.0.1:8188"
    for port in DESKTOP_CANDIDATE_PORTS:
        url = f"http://127.0.0.1:{port}"
        try:
            stats = _comfy_get_json(url, "/system_stats")
        except Exception as exc:  # noqa: BLE001 - only positive refusal permits absence
            if _connection_refused(exc):
                continue
            reason = _failure_kind(exc)
            if reason == "answered_not_comfyui":
                reason = "not_comfyui"
            elif reason == "not_answering":
                reason = "discovery_incomplete"
            return url, reason
        # A responder appeared since scan; do not bind a different answer
        # from this partial second observation.
        if not isinstance(stats, dict) or not isinstance(stats.get("system"), dict):
            return url, "not_comfyui"
        return url, "discovery_incomplete"
    if (scan.get("errors") != [] or not isinstance(scan.get("pinokio"), dict)
            or scan["pinokio"].get("available") is not False):
        return default, "discovery_incomplete"
    # Pinokio being unavailable is not itself evidence of a refused connection.
    if local._bounded_pinokio_refusal():
        # On Windows an absent APPDATA prevents a complete config read.
        import os
        if _platform() == "win32" and not os.environ.get("APPDATA"):
            return default, "discovery_incomplete"
        return default, "no_install_found"
    # A busy/unfinished worker or any response cannot prove original-endpoint
    # refusal. Do not attribute the optional API's failure to the Comfy address.
    return default, "discovery_incomplete"


def inspect_existing_selection(selection):
    """Observe the resolved human endpoint or propose a discovery candidate.

    A discovered record is still unbound; only an explicit later placement
    command can change the user's selected job identity. No writer is called.
    """
    from astrid.packs.vibecomfy import local

    from . import desktop_install
    from .targets import TargetRecord, TargetSelection

    record = selection.record
    url = record.endpoint

    def incomplete(reason="discovery_incomplete"):
        return selection, _discovery_failure(url, reason), None, None

    def matched(installations, endpoint):
        return [item for item in installations if item["endpoint"] == endpoint]

    def inspect(selected, matches):
        if len(matches) > 1:
            # Two registered identities at one endpoint are not one known install.
            ladder = new_ladder("compatible")
            ladder = with_rung(ladder, "installed", "observed", observation={"registrations": len(matches)})
            if any(item["responder"]["kind"] in ("comfyui", "other") for item in matches):
                ladder = with_rung(ladder, "reachable", "observed", observation={"endpoint": selected.record.endpoint})
                ladder = _stop_existing(ladder, "identified", "cannot_tell_which_install", selected.record.endpoint)
            else:
                ladder = _stop_existing(new_ladder("compatible"), "installed", "discovery_incomplete",
                                        selected.record.endpoint, state="unchecked")
            return selected, ladder, None, None
        installation = matches[0] if matches else None
        ladder = observe_target_rungs(selected.record, installation=installation)
        return selected, ladder, installation, None

    if selection.bound:
        if record.layout == "desktop" and _platform() != "win32":
            return inspect(selection, [])
        # On unsupported Desktop hosts an explicit generic URL remains a URL.
        # Do not require Desktop discovery for unrelated explicit endpoints.
        installations = []
        if _platform() == "win32":
            from urllib.parse import urlsplit
            try:
                installations = desktop_install.observe_installations(ports=[urlsplit(url).port])
            except (OSError, ValueError):
                if record.layout == "desktop":
                    return incomplete()
        return inspect(selection, matched(installations, url))

    try:
        scan = local.scan([8188, 8000])
        installations = scan["installations"]
        servers = scan["servers"]
        if not isinstance(installations, list) or not isinstance(servers, list):
            return incomplete()
        candidates = desktop_install.select_candidate(installations, servers)
    except (OSError, ValueError, KeyError, TypeError):
        return incomplete()

    if candidates["outcome"] == "several":
        choices = [{"label": f"{item['label']} ({item['endpoint']})"
                    if item["layout"] == "desktop" else item["label"],
                    "endpoint": item["endpoint"]} for item in candidates["choices"]]
        ladder = new_ladder("compatible")
        ladder = with_rung(ladder, "installed", "observed", observation={"candidate_count": len(choices)})
        ladder = with_rung(ladder, "reachable", "observed", observation={"candidates": choices})
        ladder = _stop_existing(ladder, "identified", "several_installs", url)
        return selection, ladder, None, choices

    if candidates["outcome"] == "one":
        endpoint = candidates["choices"][0]["endpoint"]
        # Normalization verifies loopback; it cannot import guessed filesystem facts.
        from .targets import normalize_target
        selected = TargetSelection(normalize_target({"endpoint": endpoint}), "discovery", False)
        return inspect(selected, matched(installations, endpoint))

    if len(installations) == 1:
        item = installations[0]
        selected = TargetSelection(TargetRecord(endpoint=item["endpoint"]), "discovery", False)
        return inspect(selected, [item])
    if installations:
        # No answering candidates, several registrations: no absence inference
        # and no arbitrary choice of a stale/closed/inaccessible registration.
        return incomplete()

    endpoint, reason = _empty_discovery(scan)
    selected = TargetSelection(TargetRecord(endpoint=endpoint), "discovery", False)
    return selected, _discovery_failure(endpoint, reason), None, None


def ladder_summary(ladder, *, url=None, installation=None):
    stop = ladder_stop(ladder)
    if stop is not None:
        return stop["message"] or f"{stop['rung']} was not observed."
    if ladder["through"] == "computes":
        evidence = ladder["rungs"][LADDER_RUNGS.index("computes")]["observation"]
        return (f"The selected ComfyUI at {url} is API-compatible. {evidence['message']} "
                "Workflow readiness and delivery have not been checked.")
    if installation is not None and installation["state"] == "running":
        return LADDER_TEXT["running_desktop"]["message"]
    return (f"The ComfyUI endpoint at {url} is API-compatible. "
            "Its installation identity may be unknown; compute, workflow and delivery have not been checked.")


def _separate_copy():
    # This route has no managed installer: a selected compute witness is not
    # installer availability, so never construct install argv. The limitation
    # is the route, not the release the person happens to be running.
    return {"kind": "separate_copy", "owner": "plan-94", "available": False,
            "step": "Astrid has no managed ComfyUI install for this route. "
                    "For a separate copy, manually install and start your own ComfyUI."}


def _portable_install_offer():
    """Preview the existing consent-bound Windows installer, without writes."""
    from . import comfy_portable

    alternative = {"kind": "separate_copy", "owner": "plan-94", "available": False}
    try:
        # The public install command uses the same pin, default destination,
        # host observation and disk probe. Never derive a second install plan.
        offer = comfy_portable.build_offer(None, disk_usage=comfy_portable.shutil.disk_usage)
    except (OSError, comfy_portable.PortableError):
        return {**alternative, "reason": "offer_unverified",
                "step": "I could not verify a safe official ComfyUI Portable offer. "
                        "Nothing was written. You can manually install and start your own ComfyUI."}
    if offer["status"] != "offered":
        return {**alternative, "reason": offer["refusal"]["code"],
                "step": comfy_portable.render_offer(offer)}
    return {**alternative, "available": True, "offer": offer,
            "requires_consent": "install_comfyui",
            "apply_argv": ["astrid", "generate", "install-comfyui", "--destination",
                           offer["destination"], "--apply", offer["offer_sha256"]],
            "step": (
                f"I can set up official ComfyUI Portable in {offer['destination']}: "
                f"about {offer['download_bytes'] / 1e9:.1f} GB to download, "
                f"about {offer['peak_bytes'] / 1e9:.1f} GB of additional free disk "
                f"at the peak including temporary files, about {offer['minutes']} minutes, "
                "no cost. Your previous target and placement will be kept for restoration. "
                "Only if you explicitly agree, use the exact install command in apply_argv; "
                "otherwise do nothing. After installation, follow the person-side start "
                "instructions before rechecking the target."
            )}


def ladder_next_action(ladder, *, url=None, installation=None, choices=None, bound=True):
    """Project the first missing observation into one person or agent action."""
    stop = ladder_stop(ladder)
    if stop is None:
        if bound:
            return None
        return make_next_action(
            "agent", f"Use the ComfyUI at {url} for generation only after the person says yes.",
            argv=["astrid", "generate", "settings", "set", "placement", url],
            requires_consent="attach_existing",
        )
    command = ["astrid", "generate", "targets", "--placement", url or "auto"]
    if stop["reason"] == "discovery_incomplete" and stop["rung"] == "reachable":
        return make_next_action("person", "Ask me to retry the Desktop check.", then_argv=command)
    if stop["reason"] == "closed" and installation is not None:
        command[-1] = installation["endpoint"]
    if stop["reason"] in ("stale_registration", "no_install_found", "discovery_incomplete",
                          "installation_access_denied"):
        command[-1] = "auto" if not bound or stop["reason"] == "stale_registration" else url or "auto"
    # Only conclusive absence on the owner-selected Windows route opens an
    # install offer. Stale/ambiguous/denied/closed targets keep their repair
    # or observation path; Linux managed installation is a separate card.
    if stop["reason"] == "no_install_found" and _platform() == "win32":
        alternative = _portable_install_offer()
    else:
        alternative = _separate_copy() if stop["reason"] in ("stale_registration", "no_install_found") else None
    if stop["reason"] == "several_installs":
        return make_next_action("person", LADDER_TEXT["several_installs"]["step"], choices=choices)
    wording = LADDER_TEXT.get(stop["reason"])
    if wording is None:
        step = f"Check the {stop['rung']} step ({stop['reason'] or 'not checked'}), then ask me to check again."
        return make_next_action("person", step, then_argv=command)
    step = wording["step"].format(url=url or "auto")
    if stop["reason"] == "no_install_found":
        # A digest-bound offer is a person decision, never an agent fix.
        # then_argv remains the read-only recheck, not the install command.
        step += " " + alternative["step"]
        if not alternative["available"]:
            if _platform() == "linux":
                step += " On Linux without a GPU, use ComfyUI's CPU mode."
            step += " Once it is running, ask me to recheck its local address."
    if wording["who"] == "agent":
        return make_next_action("agent", step, argv=command)
    return make_next_action("person", step, then_argv=command, alternative=alternative)


def compute_selection(selection):
    """Read launch facts only for the exact Runtime-selected attached endpoint.

    Explicit URL/env overrides still have unknown origin. Runtime placement
    names an endpoint, while the existing target record may supply its native
    launch facts (also the landed transfer gate's selection contract). The
    observer must still prove these facts against the live listener. Do not
    change the public selection, save it, or search for another endpoint.
    """
    from .targets import TargetSelection, read_target

    if not selection.bound or selection.source != "settings" or selection.record is None:
        return selection
    try:
        saved = read_target()
    except (OSError, ValueError, RuntimeError):
        return selection
    if (saved is not None and saved.owner == "human" and saved.location == "local"
            and saved.endpoint == selection.record.endpoint):
        return TargetSelection(saved, selection.source, True)
    return selection


def _compute_binding(plan, observer, device):
    """Reuse the existing read-only listener owner; never launch or adopt it."""
    import os
    import sys
    import time
    from pathlib import Path
    from types import ModuleType

    from .target_launch import LaunchVerificationError, _match_process

    deadline = time.monotonic() + 5.0
    listeners = observer.listeners(plan.endpoint, deadline=deadline)
    if len(listeners) != 1:
        raise LaunchVerificationError("the selected port has no unique native listener")
    process = _match_process(plan, listeners[0])
    if plan.previous_process and plan.previous_process != (process.pid, process.birth_id):
        raise LaunchVerificationError("the selected process birth changed")
    # The numerical child uses -I: neither user site-packages nor the script
    # directory participates in its imports. Matching an ordinary executable
    # and environment is not import equivalence, even with no PYTHON* overrides.
    # Only an actual Python option, before main.py, establishes this mode.
    python_options = []
    for arg in process.argv[1:]:
        if arg not in {"-s", "-E", "-I", "-u", "-B"}:
            break
        python_options.append(arg)
    if "-I" not in python_options:
        raise LaunchVerificationError(
            "the selected ComfyUI does not use Python's isolated (-I) import mode; "
            "its Torch may differ from the isolated compute probe")
    # The existing observer is Linux-only. Read the exact child's bounded
    # exec environment, not Agent Python's CUDA visibility/library settings.
    raw = observer._read(Path("/proc") / str(process.pid) / "environ", 1024 * 1024)
    environment = {}
    for item in raw.split(bytes((0,))):
        if not item:
            continue
        key, separator, value = item.partition(b"=")
        key = os.fsdecode(key)
        if not separator or not key or key in environment:
            raise LaunchVerificationError("the selected process environment is ambiguous")
        environment[key] = os.fsdecode(value)
    # E uses isolated Python (-I). Do not attest an environment whose
    # Python import overrides could select a different torch installation.
    if any(environment.get(name) for name in ("PYTHONPATH", "PYTHONHOME", "PYTHONUSERBASE")):
        raise LaunchVerificationError("the selected process has Python import overrides")
    # An exec-time environment cannot establish in-process device remapping.
    if any(arg.split("=", 1)[0] in {"--cuda-device", "--default-device", "--cpu", "--directml",
                                     "--oneapi-device-selector"} for arg in plan.argv):
        raise LaunchVerificationError("the selected process changes its compute device")
    stats = _comfy_get_json(plan.endpoint, "/system_stats")
    devices = stats.get("devices") if isinstance(stats, dict) else None
    if (not isinstance(devices, list) or len(devices) != 1
            or not isinstance(devices[0], dict)
            or devices[0].get("type") != "cuda"
            or type(devices[0].get("index")) is not int
            or device != f"cuda:{devices[0]['index']}"):
        raise LaunchVerificationError("the responder has not established the selected CUDA device")
    if (observer.process(process.pid, deadline=deadline) != process
            or observer.listeners(plan.endpoint, deadline=deadline) != (process,)):
        raise LaunchVerificationError("listener identity changed during compute selection")
    # -I, cwd and exec-time environment cannot describe imports performed by
    # ComfyUI or its prestartup scripts. There is no live-module observation
    # transport for another process. Never substitute a fresh child's Torch.
    if process.pid != os.getpid():
        raise LaunchVerificationError(
            "the selected listener is another process and its application/prestartup "
            "Torch imports cannot be verified by a separate interpreter")
    torch = sys.modules.get("torch")
    engine_modules = tuple(sys.modules.get(name) for name in (
        "comfy.model_management", "comfy.utils"))
    if (not isinstance(torch, ModuleType)
            or any(not isinstance(module, ModuleType) or vars(module).get("torch") is not torch
                   for module in engine_modules)):
        raise LaunchVerificationError(
            "the selected process's already-loaded ComfyUI Torch references are not established")
    return process, environment, torch, engine_modules


def observe_compute_rung(ladder, selection, *, device, backend, required_operations):
    """Extend the observed prefix only for the selected local environment.

    A configured interpreter is not inferred from an answering URL or from
    the Agent's Python. This opt-in probe is distinct from endpoint readiness;
    workflow and editor delivery remain the owners of their later rungs.
    """
    from copy import deepcopy
    from pathlib import Path

    if ladder["through"] != "compatible":
        raise ValueError("compute requires a fresh compatible-prefix observation")
    result = deepcopy(ladder)
    result["through"] = "computes"
    for later in ("computes", "workflow_ready", "delivered"):
        result = with_rung(result, later, "unchecked", reason=(
            "not_reached" if ladder_stop(ladder) is not None else None))
    if ladder_stop(ladder) is not None:
        return result

    def unknown(reason, message):
        return with_rung(result, "computes", "unchecked", reason=reason, message=message)

    if not selection.bound:
        return unknown("selection_required", "Choose and consent to the existing endpoint before checking its environment.")
    if backend == "mps" or _platform() == "darwin":
        return unknown("backend_owned_elsewhere", "Use the existing Apple Silicon MPS readiness path; CUDA has not been checked.")
    record = selection.record
    if (record is None or record.location != "local" or record.owner != "human"
            or record.layout == "unknown" or not record.root or not record.python):
        return unknown("interpreter_required", "The selected ComfyUI interpreter is not known; do not probe the Agent Python or guess from its endpoint.")
    if ladder["rungs"][1]["observation"].get("endpoint") != record.endpoint:
        return unknown("interpreter_binding_unverified", "The existing readiness observation does not match the selected endpoint.")
    try:
        if not Path(record.root).is_dir() or not Path(record.python).is_file():
            return unknown("interpreter_required", "The selected ComfyUI interpreter or root could not be verified.")
    except OSError:
        return unknown("interpreter_required", "Access to the selected ComfyUI environment could not be verified.")

    from . import gpu_environment
    from .target_launch import (
        LaunchVerificationError,
        ProcLaunchObserver,
        _revalidate,
        prepare_target_launch,
    )

    # E validates the actual operator/dtype request before any process runs.
    request, reason, message = gpu_environment._compute_request(
        record.python, device, backend, required_operations,
    )
    if request is None:
        return unknown(reason, message)
    if _platform() != "linux":
        return unknown("interpreter_binding_unverified",
                       "Native listener-to-interpreter evidence is unavailable on this platform; compute has not been checked.")
    try:
        plan = prepare_target_launch(selection)
        observer = ProcLaunchObserver()
        before = _compute_binding(plan, observer, device)
        _revalidate(plan, record)
    except LaunchVerificationError as exc:
        return unknown("interpreter_binding_unverified",
                       f"Compute has not been checked: {exc}. Keep the endpoint and "
                       "check this ComfyUI's Python import environment and device manually.")
    except (OSError, ValueError, RuntimeError, IndexError):
        return unknown("interpreter_binding_unverified",
                       "The responder's exact Python and CUDA device could not be verified. Keep the endpoint; check its selected environment.")
    # A live-process attestation uses the actual retained ComfyUI Torch object
    # in that same native process. Standalone child probes remain diagnostics;
    # neither their import mode nor their successful result grants this rung.
    evidence = gpu_environment.probe_compute(
        plan.python, device=device, backend=backend,
        required_operations=request["required_operations"], environ=before[1],
        cwd=plan.root, torch_module=before[2],
    )
    try:
        _revalidate(plan, record)
        after = _compute_binding(plan, observer, device)
        if before != after:
            raise LaunchVerificationError("the selected compute binding changed")
    except (OSError, ValueError, RuntimeError, IndexError):
        return unknown("compute_binding_changed",
                       "The selected listener or environment changed during the compute check; recheck the same selection.")
    if (evidence.get("execution_kind") != "selected_process"
            or evidence.get("execution_pid") != before[0].pid):
        return unknown("interpreter_binding_unverified",
                       "The numerical result did not come from the selected running process. "
                       "Keep the endpoint and check its ComfyUI environment manually.")
    if evidence["ok"] is True:
        return with_rung(result, "computes", "observed", observation=evidence)
    reason = evidence["cause"] or "probe_failed"
    state = ("unchecked" if reason in {"interpreter_required", "device_required",
                                     "operations_required", "unsupported_backend"}
             else "failed")
    return with_rung(result, "computes", state, reason=reason,
                     observation=evidence, message=evidence["message"])


def compute_next_action(ladder, *, prior_action, placement, device, backend, required_operations):
    """Retain the first existing-install stop/attach action; never install on compute failure."""
    stop = ladder_stop(ladder)
    if stop is None:
        return None
    if stop["rung"] != "computes" or prior_action is not None:
        return prior_action
    if stop["reason"] == "backend_owned_elsewhere":
        return make_next_action("person", stop["message"])
    if stop["reason"] in {"interpreter_required", "device_required", "operations_required",
                          "unsupported_backend", "selection_required",
                          "interpreter_binding_unverified", "compute_selection_changed"}:
        return make_next_action("person", stop["message"])
    argv = ["astrid", "generate", "targets", "--placement", placement,
            "--through", "computes", "--compute-backend", backend]
    if device is not None:
        argv += ["--compute-device", device]
    for operation in required_operations or ():
        argv += ["--required-operation", operation]
    argv += ["--json"]
    evidence = stop["observation"] or {}
    step = evidence.get("works") or stop["message"]
    return make_next_action("person", step + " Keep the same selected target when rechecking.", then_argv=argv)


def _mirror_next_action(action):
    from copy import deepcopy

    if action["who"] == "person":
        return {"scope": "attached_target", "details": {
            "guidance": action["step"], "who": "person",
            "then_argv": deepcopy(action["then_argv"]),
        }}
    details = {"guidance": action["step"], "who": "agent"}
    scope = "read_only"
    if action.get("requires_consent") == "attach_existing":
        scope = "attached_target"
        details["requires_consent"] = "attach_existing"
    return {"argv": deepcopy(action["argv"]), "scope": scope, "details": details}


def readiness_envelope(*, entry=None, target=None, issues=(), fixes=(), attempt_count=None,
                       ladder=None, next_action=None, plan=None) -> ReadinessEnvelope:
    """Project observations once; unknown version facts do not become issues."""
    from copy import deepcopy

    from .setup_contract import uses_setup_contract, validate_setup_envelope
    issues = [deepcopy({**issue, 'details': issue.get('details', {})}) for issue in issues]
    # An attached target's fix names what the person does on their own ComfyUI; it has no argv to run.
    fixes = [deepcopy({**fix, **({'argv': list(fix['argv'])} if isinstance(fix.get('argv'), tuple) else {}),
              'details': fix.get('details', {})})
             for fix in fixes]
    target_payload = deepcopy(target.as_dict() if hasattr(target, 'as_dict') else target)
    if ladder is None:
        if next_action is not None:
            raise ValueError("next_action requires a readiness ladder")
    else:
        ladder = deepcopy(ladder)
        stop = ladder_stop(ladder)
        ladder["stopped_at"] = stop["rung"] if stop is not None else None
        if stop is not None:
            rung = stop["rung"]
            code = "rung_unchecked" if stop["state"] == "unchecked" else LADDER_ISSUE_CODES[rung]
            issue = {"code": code, "severity": "error",
                     "message": stop["message"] or f"{rung} was not observed",
                     "details": {"rung": rung, "reason": stop["reason"], "field": "target"}}
            matching = [index for index, item in enumerate(issues)
                        if item["code"] == code and item["details"].get("rung") == rung]
            if not matching:
                issues.append(issue)
            else:
                # Current rung evidence owns this issue, even when callers compose
                # duplicate issues or carry one from an earlier observation.
                issues[matching[0]] = issue
                for index in reversed(matching[1:]):
                    del issues[index]
            if next_action is None:
                endpoint = (target_payload or {}).get("endpoint") or "auto"
                next_action = make_next_action(
                    "person", f"Check the {rung} step ({stop['reason'] or 'not checked'}), then ask me to check again.",
                    then_argv=["astrid", "generate", "targets", "--placement", endpoint],
                )
        if next_action is not None:
            if not isinstance(next_action, dict):
                raise ValueError("next_action must be an action object")
            try:
                next_action = make_next_action(**next_action)
            except TypeError as exc:
                raise ValueError("invalid readiness next_action") from exc
        mirror = [] if next_action is None else [_mirror_next_action(next_action)]
        if fixes and fixes != mirror:
            raise ValueError("ladder fixes must mirror the single next_action")
        fixes = mirror
    status = ('blocked' if any(issue['severity'] == 'error' for issue in issues) else
              'ready_with_warnings' if issues else 'ready')
    envelope = {'entry': deepcopy(entry),
            'target': target_payload,
            'status': status, 'issues': issues, 'fixes': fixes}
    if plan is not None:
        # Never publish a plan whose original producer identity would be changed
        # by either the normal or blocked credential transport.
        from astrid.core.contracts.errors import redact_credential_data

        if redact_credential_data(plan) != plan:
            raise ValueError("requirements producer returned non-public plan data")
        envelope["plan"] = deepcopy(plan)
    if ladder is not None:
        envelope["ladder"] = ladder
        envelope["next_action"] = next_action
        if attempt_count is not None or uses_setup_contract(envelope):
            raise ValueError("readiness ladder cannot opt into the strict setup contract")
    if attempt_count is not None or uses_setup_contract(envelope):
        # The caller counts actual attempts; constructing/serializing is not one.
        envelope['attempt_count'] = 0 if attempt_count is None else attempt_count
        validate_setup_envelope(envelope)
    return envelope


class GenerationReadinessError(AstridError, ValueError):
    """The same blocked payload is available to CLI, SDK and MCP adapters."""

    def __init__(self, envelope: ReadinessEnvelope, *, task_id: str | None = None):
        from astrid.core.contracts.errors import _redact_credential_data
        self.readiness = readiness_envelope(**{key: envelope[key] for key in
            ('entry', 'target', 'issues', 'fixes', 'attempt_count', 'ladder', 'next_action', 'plan') if key in envelope})
        self.readiness = _redact_credential_data(self.readiness)
        if 'plan' in envelope and self.readiness.get('plan') != envelope['plan']:
            raise ValueError("requirements producer returned non-public plan data")
        self.task_id = task_id
        if 'attempt_count' in self.readiness and self.readiness['status'] != 'blocked':
            raise ValueError('a setup readiness error requires a blocking issue')
        if not self.readiness['issues']:
            raise ValueError('a readiness error needs an issue')
        issue = next((item for item in self.readiness['issues'] if item['severity'] == 'error'), self.readiness['issues'][0])
        fix = self.readiness['fixes'][0] if self.readiness['fixes'] else None
        import shlex
        # An attached fix is a person's action on their own ComfyUI, not a command to run.
        recovery = (shlex.join(fix['argv']) if fix and 'argv' in fix
                    and fix.get('who', 'agent') == 'agent' and not fix.get('placeholders') else None)
        if issue['code'] == 'generation_route_unqualified':
            recovery = issue['details'].get('fix') or recovery
        super().__init__(issue['message'], code=issue['code'],
                         field=issue['details'].get('field'),
                         recovery_command=recovery, fix=issue['details'].get('fix'),
                         state_snapshot={'readiness': self.readiness})

    def to_envelope(self) -> dict[str, Any]:
        from copy import deepcopy
        return {**deepcopy(self.readiness), 'status': 'blocked', 'task_id': self.task_id}


def generation_error(error: Any, *, entry=None, target=None, code=None,
                     details=None, fixes=(), task_id=None, attempt_count=None) -> GenerationReadinessError:
    """Normalize old engine/ExecError spellings at the generation boundary."""
    if isinstance(error, GenerationReadinessError):
        return error
    from collections.abc import Mapping
    if isinstance(error, Mapping) and {'entry', 'target', 'status', 'issues', 'fixes'} <= error.keys():
        return GenerationReadinessError(error, task_id=task_id or error.get('task_id'))
    task_id = task_id or getattr(error, 'task_id', None)
    readiness = getattr(error, 'readiness', None)
    if isinstance(readiness, dict):
        return GenerationReadinessError(readiness, task_id=task_id)
    if callable(getattr(error, 'astrid_error_fields', None)):
        from astrid.core.contracts.errors import coerce_astrid_error

        error = coerce_astrid_error(error)
        if error.fix:
            details = {'fix': error.fix, **(details or {})}
    get = error.get if isinstance(error, Mapping) else lambda key, default=None: getattr(error, key, default)
    category = get('category') or get('sdk_category')
    native = code or get('code') or {
        'validation': 'input_rejected', 'missing_input': 'input_rejected',
        'precondition': 'missing_dependency', 'runtime': 'generation_failed',
    }.get(category, 'generation_failed')
    normalized = _CORE_CODES.get(native, native)
    detail = {**(get('details') or {}), **(details or {})}
    diagnostic = get('engine_diagnostic')
    if isinstance(diagnostic, Mapping):
        detail['engine_diagnostic'] = {key: diagnostic[key] for key in
            ('code', 'node_id', 'node_class', 'exception_type', 'oom') if key in diagnostic}
    if normalized == 'generation_route_unqualified':
        detail['fix'] = get('fix') or get('recovery_command')
    for key in ('sdk_category', 'sdk_error'):
        if get(key):
            detail.setdefault(key, get(key))
    if normalized != native:
        detail['engine_code'] = native
    if get('field'):
        detail.setdefault('field', get('field'))
    message = get('message') or get('cause') or str(error)
    if normalized == 'input_rejected':
        import re
        match = re.search(r"(?:input|inputs for) '([^']+)'", message)
        if match:
            detail.setdefault('field', match[1])
        else:
            match = re.search(r'(?:unsupported entry inputs|missing required entry inputs|duplicate input values): (.+)', message)
            if match:
                names = match[1].split(', ')
                detail.setdefault('field', names[0])
                if len(names) > 1:
                    detail.setdefault('fields', names)
        detail.setdefault('constraint', message)
    issue = {'code': normalized, 'severity': 'error', 'message': message, 'details': detail}
    from .setup_contract import uses_setup_contract
    fixes = list(fixes)
    if uses_setup_contract({'issues': [issue], 'fixes': fixes}):
        issue['fix_ids'] = [fix['id'] for fix in fixes if 'id' in fix]
    return GenerationReadinessError(readiness_envelope(entry=entry, target=target,
        issues=[issue], fixes=fixes, attempt_count=attempt_count), task_id=task_id)


def compare_versions(recorded: dict[str, Any], observed: dict[str, Any]) -> list[ReadinessIssue]:
    """Different known versions warn; unknown recorded/observed facts are silent."""
    from packaging.specifiers import InvalidSpecifier, SpecifierSet
    from packaging.version import InvalidVersion, Version
    issues = []
    for name, version in recorded.items():
        current = observed.get(name)
        if not isinstance(version, str) or not isinstance(current, str):
            continue
        try:
            actual = Version(current)
            try:
                different = Version(version) != actual
            except InvalidVersion:
                constraint = SpecifierSet(version)
                if not str(constraint):
                    continue
                different = actual not in constraint
        except (InvalidVersion, InvalidSpecifier):
            continue
        if different:
            issues.append({'code': 'version_drift', 'severity': 'warning',
                           'message': f'{name} recorded version differs from the selected target',
                           'details': {'name': name, 'recorded': version, 'observed': current}})
    return issues


@dataclass(frozen=True)
class LocalGenerationReadiness:
    """A deterministic, side-effect-free local runtime readiness result."""

    ready: bool
    reason: str = ""
    recovery_command: str = ""
    entry: dict[str, Any] | None = None
    target: Any = None
    issues: tuple[ReadinessIssue, ...] = ()
    fixes: tuple[ReadinessFix, ...] = ()

    def to_envelope(self) -> ReadinessEnvelope:
        issues = self.issues
        if not self.ready and not issues:
            issues = ({'code': 'engine_not_found', 'severity': 'error',
                       'message': self.reason, 'details': {}},)
        return readiness_envelope(entry=self.entry, target=self.target,
                                  issues=issues, fixes=self.fixes)


def _gpu_guidance(mode: str | None = None) -> str:
    from .placement import registered_machine_kinds

    alternatives = ''.join(f' or --placement {kind}' for kind in registered_machine_kinds())
    guidance = f'Generation needs a local GPU{alternatives}.'
    if mode == 'tts':
        guidance += (' For voice, explicitly choose Edge TTS through '
                     'generation.generate_speech with provider=edge-tts.')
    return guidance


def _feature_is_missing(feature: str, value: Any) -> bool:
    """Return whether a generation feature value is absent for preflight.

    Keep this small predicate here instead of importing the executor's
    ``_common`` module: preflight runs before capability admission and must
    remain independent of executor/runtime imports.
    """

    if value is None:
        return True
    if feature == "count":
        return not bool(value)
    if isinstance(value, str):
        return not value.strip()
    return False


def validate_generation_request(
    registry: Any,
    *,
    model: str,
    mode: str,
    execution: str,
    inputs: dict[str, Any] | None = None,
    modality: str | None = None,
    required_features: tuple[str, ...] | None = None,
) -> tuple[Any, Any]:
    """Validate a generation request before dry-run or kernel admission.

    This is the shared model → mode → execution matrix check used by typed
    generation facades and generic ``sdk.invoke``.  It also enforces the
    model-declared required inputs, notably ``image_end_ref`` for FLF video.
    The function performs no filesystem, network, runtime, or ledger writes.
    """

    from astrid.sdk.exceptions import (
        CapabilityMissingInputError,
        CapabilityValidationError,
    )

    if not isinstance(mode, str) or not mode.strip():
        raise CapabilityValidationError(
            "generation mode must be a non-empty string"
        )
    if not isinstance(execution, str) or not execution.strip():
        raise CapabilityValidationError(
            "generation execution must be one of the model's declared "
            "backends; provide execution='local' or execution='cloud'"
        )
    if execution == "codex" and (not isinstance(model, str) or not model.strip()):
        # Catalog-free Codex: Codex drives its own image tool, so no
        # catalog (model, mode) cell selects anything. Validate the mode
        # and its required inputs directly; a supplied codex_model is the
        # Codex model and is validated by the executor/backend.
        codex_modes = ("t2i", "i2i", "edit", "inpaint", "outpaint", "upscale")
        if modality is not None and modality != "image":
            raise CapabilityValidationError(
                f"Codex execution is an image backend, not a {modality} model"
            )
        if mode not in codex_modes:
            raise CapabilityValidationError(
                f"Codex mode {mode!r} is not available. "
                f"Available modes: {', '.join(codex_modes)}"
            )
        codex_required = (
            ("prompt",) if mode == "t2i" else ("prompt", "image_ref")
        )
        required = codex_required if required_features is None else required_features
        request_inputs = inputs or {}
        missing = [
            feature
            for feature in required
            if _feature_is_missing(feature, request_inputs.get(feature))
        ]
        if missing:
            joined = ", ".join(sorted(missing))
            pronoun = "it" if len(missing) == 1 else "them"
            raise CapabilityMissingInputError(
                f"Codex mode {mode!r} requires: {joined}. "
                f"Provide {pronoun} before admission and retry."
            )
        from types import SimpleNamespace

        return None, SimpleNamespace(
            requires=codex_required,
            supports=codex_required,
            backends={"codex": None},
        )
    if not isinstance(model, str) or not model.strip():
        raise CapabilityValidationError(
            "generation model must be a non-empty string"
        )

    try:
        entry, mode_spec = registry.get_by_mode(model, mode)
    except (KeyError, TypeError, AttributeError) as exc:
        raise CapabilityValidationError(str(exc)) from exc

    if modality is not None and getattr(entry, "modality", None) != modality:
        raise CapabilityValidationError(
            f"model {model!r} is a {getattr(entry, 'modality', 'unknown')} "
            f"model, not a {modality} model"
        )

    backend_ids = tuple(sorted(getattr(mode_spec, "backends", {})))
    if execution not in backend_ids:
        available = ", ".join(backend_ids) or "none"
        raise CapabilityValidationError(
            f"Execution {execution!r} is not available for model {model!r} "
            f"mode {mode!r}. Available backends: {available}"
        )

    request_inputs = inputs or {}
    required = (
        getattr(mode_spec, "requires", ())
        if required_features is None
        else required_features
    )
    missing = [
        feature
        for feature in required
        if _feature_is_missing(feature, request_inputs.get(feature))
    ]
    if missing:
        joined = ", ".join(sorted(missing))
        pronoun = "it" if len(missing) == 1 else "them"
        raise CapabilityMissingInputError(
            f"model {model!r} mode {mode!r} requires: {joined}. "
            f"Provide {pronoun} before admission and retry."
        )

    from astrid.core.generation.availability import require_model_available
    require_model_available(model, mode, execution)
    return entry, mode_spec


def _module_available(module_name: str) -> bool:
    """Return whether *module_name* can be discovered without importing it."""

    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        # ``find_spec('comfy.cmd.main')`` raises when an optional parent package
        # is absent (and malformed __spec__ objects can raise ValueError).
        return False


def _comfyui_runtime_available() -> bool:
    """Discover a legacy local ComfyUI in the current Python environment or PATH."""

    if _module_available("comfy.cmd.main"):
        return True
    executable = shutil.which("comfyui")
    return bool(executable)


def _managed_install_fix() -> ReadinessFix | None:
    """Describe the indexed local installer for this host without running it."""
    import platform
    from astrid.core.generation.engine_contracts import EngineError
    from astrid.core.generation.engine_local_endpoint import default_engine_root
    from astrid.core.generation.engine_recipe import load_recipe_index, load_recipe_model_lock

    # The current local execution adapter supports Linux x86_64. Do not offer
    # its recipe on another machine, or infer a CUDA platform from the CPU pod.
    if platform.system() != 'Linux' or platform.machine().lower() not in {'x86_64', 'amd64'}:
        return None
    try:
        candidates = [row for row in load_recipe_index().entries
                      if row.engine == 'comfyui'
                      and row.platform.startswith('linux-x86_64-')]
        if len(candidates) != 1:
            return None
        recipe = candidates[0]
        root = default_engine_root(recipe.engine)
    except (EngineError, OSError):
        return None
    try:
        model_bytes = sum(model.bytes for model in load_recipe_model_lock(
            recipe.engine, recipe.platform).models)
    except (EngineError, OSError):
        model_bytes = None
    scope = f'installs Astrid-managed ComfyUI under {root}; user scope; no system changes'
    size = (f'at least {model_bytes} bytes of locked models; additional runtime download size unknown'
            if model_bytes is not None else 'size unknown')
    return {'argv': ['astrid', 'engines', 'install', recipe.engine,
                     '--platform', recipe.platform, '--placement', 'local'],
            'scope': 'managed_write',
            'details': {'bytes': model_bytes, 'size_scope': 'locked_models',
                        'additional_bytes': None, 'scope': scope,
                        'guidance': f'{scope}; {size}'}}


def _registered_managed_engine() -> dict[str, str] | None:
    """The registered managed ComfyUI engine's owner and loopback endpoint, or None.

    Deterministic: reads the recorded install root and the recipe's port only.
    It does not probe health; the run-time verifier does that.
    """
    from .engine_contracts import EngineError
    from .engine_local_endpoint import DEFAULT_PLATFORM, recorded_engine_root
    from .engine_recipe import load_recipe

    try:
        root = recorded_engine_root("comfyui")
    except EngineError:
        return None
    if root is None:
        return None
    recipe = load_recipe("comfyui", DEFAULT_PLATFORM)
    return {"owner": "astrid", "endpoint": f"http://127.0.0.1:{recipe.start.port}", "root": root}


def check_local_generation_readiness(
    entry: Any,
    mode: str,
    *,
    python_executable: str | None = None,
    require_managed_runtime: bool = True,
    legacy_local: bool = True,
) -> LocalGenerationReadiness:
    """Check deterministic prerequisites for a selected local model path.

    This is deliberately narrower than a runtime smoke test.  In particular,
    it does not probe a configured HTTP URL: Astrid starts a managed local
    server when the runtime is installed, and a configured/temporarily offline
    endpoint is a runtime condition rather than an unsupported installation.
    """

    mode_spec = getattr(entry, "modes", {}).get(mode)
    backend_spec = getattr(mode_spec, "backends", {}).get("local") if mode_spec else None
    template = getattr(backend_spec, "template", "") if backend_spec else ""
    if not isinstance(template, str) or not template.strip():
        return LocalGenerationReadiness(
            ready=False,
            reason=(
                f"local generation for model {getattr(entry, 'id', '<unknown>')!r} "
                f"mode {mode!r} has no configured VibeComfy template"
            ),
            recovery_command=(
                "inspect the model registry and configure a local template, "
                "or choose a declared cloud/codex backend"
            ),
        )

    if legacy_local and not _module_available("vibecomfy"):
        return LocalGenerationReadiness(
            ready=False,
            reason=(
                "local generation requires the 'vibecomfy' Python package; "
                "it is not installed in the Python environment Astrid is using"
            ),
            recovery_command=(
                "VibeComfy ships with Astrid; if it is missing, run the normal Astrid update "
                "in a terminal outside chat: "
                "curl -fsSL https://astrid.haus/install | sh -s -- --update (macOS/Linux); "
                "Windows PowerShell: & ([scriptblock]::Create((irm https://astrid.haus/install.ps1))) --update"
            ),
        )

    managed_ready = not require_managed_runtime or (
        _registered_managed_engine() is not None if not legacy_local
        else _comfyui_runtime_available()
    )
    if require_managed_runtime and not managed_ready:
        install = _managed_install_fix()
        attach = ['astrid', 'generate', 'image', '--placement', 'http://127.0.0.1:8188']
        import shlex
        guidance = f"start your existing ComfyUI and attach with {shlex.join(attach)}"
        if install:
            guidance = f"{shlex.join(install['argv'])} ({install['details']['guidance']}); or {guidance}"
        guidance += "; ComfyUI version provenance is unknown until the selected runtime is observed"
        return LocalGenerationReadiness(
            ready=False,
            reason=(
                ("local generation requires a ComfyUI runtime; no managed engine is installed or registered"
                 if not legacy_local else
                 "legacy local generation requires a ComfyUI runtime ('comfy.cmd.main' "
                 "or the 'comfyui' CLI); neither is installed or discoverable")
                + '. ' + _gpu_guidance(mode)
            ),
            recovery_command=guidance,
            fixes=(
                *((install,) if install else ()),
                {'argv': attach, 'scope': 'read_only',
                 'details': {'guidance': 'Attach after starting your existing ComfyUI'}},
            ),
        )

    return LocalGenerationReadiness(ready=True)


def require_local_generation_readiness(
    entry: Any,
    mode: str,
    *,
    python_executable: str | None = None,
) -> None:
    """Raise a public precondition error when local readiness is absent."""

    result = check_local_generation_readiness(
        entry,
        mode,
        python_executable=python_executable,
    )
    if result.ready:
        return

    from astrid.sdk.exceptions import CapabilityPreconditionError

    raise CapabilityPreconditionError(
        f"Local generation is not ready: {result.reason}. "
        f"Next: {result.recovery_command}"
    )


def _installed_managed_target(entry_id=None):
    """Bind an installed ComfyUI through its existing receipt/custody verifier."""
    from .backends.comfy_target import ComfyTarget, ComfyTargetClient
    from .engine_contracts import EngineError
    from .engine_local_endpoint import EntryAssetsNotReady, local_engine_endpoint, recorded_engine_root
    from .targets import TargetRecord

    try:
        root = recorded_engine_root('comfyui')
        if root is None:
            return None
        installed = local_engine_endpoint('comfyui', root=root,
            **({'entry_id': entry_id} if entry_id is not None else {}))
    except EntryAssetsNotReady as exc:
        from .asset_gaps import asset_readiness
        raise GenerationReadinessError(asset_readiness(exc.entry_id, models=exc.assets,
            target={'root': root, 'owner': 'astrid'})) from exc
    except EngineError as exc:
        if exc.code == 'engine_not_installed':
            # A deleted locked model can fail installed health before workflow
            # compilation. Preserve the refusal, but name the actual asset fix.
            from .asset_gaps import asset_readiness
            from .asset_alignment import selected_target
            from .model_downloader import _root_and_destination, _validate_model
            try:
                selected = selected_target()
                missing = []
                for model in selected.locked_models:
                    relative, _url = _validate_model(model)
                    _, path = _root_and_destination(str(selected.models_root), relative)
                    if not path.exists():
                        missing.append(model.destination)
            except (EngineError, OSError, ValueError):
                missing = []
            if missing:
                raise GenerationReadinessError(asset_readiness(None, models=missing,
                    target={'root': str(selected.root), 'endpoint': selected.url, 'owner': 'astrid'})) from exc
        fix = _managed_install_fix()
        raise generation_error(
            ValueError('The installed managed ComfyUI engine is not ready; repair its installation. '
                       + _gpu_guidance()),
            code='engine_not_found', details={'field': 'target', 'engine_code': exc.code},
            fixes=(() if fix is None else (fix,)),
        ) from exc
    endpoint = installed.endpoint
    facts = {'object_info_sha256': endpoint.health.object_info_sha256}
    binding = getattr(installed, 'model_root_binding', None)
    if binding is not None:
        facts['model_root'] = binding.as_dict()
    client = ComfyTargetClient(ComfyTarget(endpoint.url, 'managed', facts))
    client.generation_target = TargetRecord(
        owner='astrid', endpoint=endpoint.url, root=root, layout='git',
        facts=facts, verified_at=endpoint.health.checked_at,
    )
    return client


def _select_generation_target(target: str, *, repo=None, entry_id=None, defer_managed=False):
    """Select and probe one Comfy target without changing machine config.

    ``None`` selects managed lifecycle; a returned client owns only HTTP I/O.
    Only unbound discovery may fall back to the existing managed lifecycle.
    A saved or transient human address remains bound when unreachable.
    """
    from astrid.core.contracts.errors import AstridError
    from astrid.core.generation.backends.comfy_target import ComfyTarget, ComfyTargetClient
    from astrid.core.generation.targets import TargetConfigError, resolve_target

    from astrid.core.generation.placement import registered_machine_kinds

    if isinstance(target, str) and target not in ("auto", "managed") and "://" not in target:
        if target in registered_machine_kinds():
            raise AstridError(
                f"{target} generation requires an explicitly prepared target; automatic provisioning is unavailable",
                code="COMFY_TARGET_UNSUPPORTED", field="target",
                fix="Select the machine through generation placement or use --placement managed locally",
            )
    try:
        selection = resolve_target(target, repo=repo)
        record = selection.record
        if record is None or record.owner == "astrid":
            if defer_managed:
                return None
            return _installed_managed_target(**({'entry_id': entry_id} if entry_id is not None else {}))
        if record.endpoint is None:
            raise AstridError(
                "Selected human ComfyUI target has no endpoint; launch it with explicit consent first",
                code="COMFY_TARGET_UNAVAILABLE", field="target",
                fix="Launch the selected ComfyUI and explicitly select its loopback URL",
            )
        url = record.endpoint
        client = ComfyTargetClient(ComfyTarget(url, "attached"))
    except GenerationReadinessError:
        raise
    except TargetConfigError as exc:
        raise AstridError(
            str(exc), code="COMFY_TARGET_INVALID", field="target",
            fix="Repair the saved ComfyUI config or explicitly select a loopback URL or managed target",
        ) from exc
    except (TypeError, ValueError) as exc:
        raise AstridError(
            str(exc), code="COMFY_TARGET_INVALID", field="target",
            fix="Use --placement auto, --placement managed, or http://127.0.0.1:<port>",
        ) from exc
    try:
        facts = client.request_json("/system_stats", timeout=1.0)
        if not isinstance(facts, dict) or not isinstance(facts.get("system"), dict):
            raise ValueError("target did not return ComfyUI system facts")
    except (OSError, ValueError, TimeoutError) as exc:
        if not selection.bound:
            return None
        raise AstridError(
            f"ComfyUI target {url} is unavailable: {exc}",
            code="COMFY_TARGET_UNAVAILABLE", field="target",
            fix=f"Start ComfyUI at {url}, or use --placement managed with an installed ComfyUI runtime",
            state_snapshot={'target': record.as_dict()},
        ) from exc
    client = ComfyTargetClient(ComfyTarget(client.target.url, "attached", {**record.facts, **facts}))
    from dataclasses import replace
    from datetime import datetime, timezone
    client.generation_target = replace(record, facts={**record.facts, **facts},
        verified_at=datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'))
    return client


def select_generation_target(target: str, *, repo=None, runpod_owner: RunPodGenerationOwner | None = None,
                             entry_id: str | None = None, mode: str | None = None,
                             defer_managed: bool = False):
    """Probe the bound target, optionally leaving managed binding to the host."""
    try:
        from astrid.core.generation.placement import is_runpod_placement
        if is_runpod_placement(target) and runpod_owner is not None:
            return call_runpod_owner(runpod_owner.validation_target)
        return _select_generation_target(target, repo=repo, defer_managed=defer_managed,
            **({'entry_id': entry_id} if entry_id is not None else {}))
    except AstridError as exc:
        if isinstance(exc, GenerationReadinessError) and exc.code == 'engine_not_found':
            envelope = exc.to_envelope()
            envelope['entry'] = envelope['entry'] or (
                {'id': entry_id, 'engine': 'comfyui', 'mode': mode} if entry_id else None)
            if mode == 'tts':
                envelope['issues'] = [{**issue, 'message': issue['message'].replace(
                    _gpu_guidance(), _gpu_guidance(mode))}
                                      for issue in envelope['issues']]
            raise GenerationReadinessError(envelope) from exc
        if isinstance(exc, GenerationReadinessError) and any(
                fix.get('scope') == 'attached_target' for fix in exc.readiness.get('fixes', [])):
            # Attached advice names the person's own ComfyUI; re-wrapping it would add align, which writes to the managed engine.
            raise
        if isinstance(exc, GenerationReadinessError) and entry_id and all(
                issue['code'] in {'missing_model', 'missing_node_pack'} for issue in exc.readiness['issues']):
            from .asset_gaps import asset_readiness
            raise GenerationReadinessError(asset_readiness(entry_id,
                nodes=[issue['details']['node'] for issue in exc.readiness['issues'] if issue['code'] == 'missing_node_pack'],
                models=[issue['details']['model'] for issue in exc.readiness['issues'] if issue['code'] == 'missing_model'],
                target=exc.readiness['target'])) from exc
        snapshot = exc.state_snapshot.get('target')
        selector = (snapshot or {}).get('endpoint') or target
        argv = ['astrid', 'generate', 'targets', '--placement', selector]
        raise generation_error(exc, target=snapshot,
            fixes=[{'argv': argv, 'scope': 'read_only', 'details': {'guidance': exc.fix}}]) from exc


MACHINE_WORK_SCHEMA = "astrid.machine-work.v1"


def _machine_asset_value(asset: Mapping[str, Any], field: str) -> Any:
    """A manifest row's non-empty value for ``field``, or None when it declares nothing."""
    value = asset.get(field)
    return value if value is not None and not (isinstance(value, str) and not value) else None


def machine_work_plan(*, entry: str | None, engine: str, platform: str,
                      assets: Sequence[Mapping[str, Any]] = (),
                      installed: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """What one job makes its machine download and install, from declarations only.

    ``assets`` are the job manifest's rows — the same rows ``astrid generate
    align`` fetches on the machine; ``installed`` is the claim's installation
    receipt snapshot, or None before a machine has one. The row's own
    declaration and the recipe's packaged model lock decide provenance: a
    declared model is priced for download when it names a source or the lock
    pins that exact destination, and its digest and size fall back to the lock's
    pin. One that names no source at all cannot be fetched on a locked machine,
    so it is refused here — with the same ``missing_model`` readiness the local
    path raises — before any claim is made.

    Reads declarations only: no machine observation, no network and no write,
    so it is safe (and cheap) before a paid claim and a warm job re-reads its
    own claim instead of asking the machine.
    """
    from .asset_gaps import asset_readiness
    from .engine_contracts import EngineError
    from .engine_recipe import load_recipe, load_recipe_model_lock

    recipe = load_recipe(engine, platform)
    try:
        locked = {row.destination: row for row in load_recipe_model_lock(engine, platform).models}
    except (EngineError, OSError, ValueError):
        locked = {}
    rows, absent = [], []
    for asset in assets:
        name, subdir = asset.get("name"), asset.get("subdir") or ""
        destination = f"{subdir}/{name}" if subdir not in ("", ".") else str(name)
        pinned = locked.get(destination)
        url = _machine_asset_value(asset, "url") or (pinned.url if pinned is not None else None)
        size = _machine_asset_value(asset, "size")
        if size is None:
            size = _machine_asset_value(asset, "size_bytes")
        if size is None and pinned is not None:
            size = pinned.bytes
        if url is None and pinned is None:
            absent.append(destination)
            continue
        rows.append({"name": str(name), "subdir": subdir, "destination": destination, "url": url,
                     "sha256": _machine_asset_value(asset, "sha256") or (pinned.sha256 if pinned is not None else None),
                     "size": int(size or 0)})
    if absent:
        raise GenerationReadinessError(asset_readiness(entry, models=sorted(set(absent))))
    # The statement is what the workflow needs; whether this claim already has a
    # machine is observation, so it stays out of the digest a warm job re-reads.
    statement = {
        "schema": MACHINE_WORK_SCHEMA, "entry": entry, "engine": engine, "platform": platform,
        "download": {"models": rows, "bytes": sum(row["size"] for row in rows)},
        "install": {"sources": [source.name for source in recipe.sources]},
    }
    plan = {**statement, "install": {**statement["install"], "installed": installed is not None}}
    plan["digest"] = "sha256:" + hashlib.sha256(
        json.dumps(statement, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return plan


def require_generation_target_readiness(entry: Any, mode: str, client: Any) -> None:
    """Require a selected engine without probing the Agent Python environment."""
    from astrid.core.contracts.errors import AstridError

    readiness = check_local_generation_readiness(
        entry, mode, require_managed_runtime=client is None, legacy_local=False,
    )
    if not readiness.ready:
        error = AstridError(
            readiness.reason, code="COMFY_TARGET_NOT_READY", field="target",
            fix=(readiness.recovery_command + "; use --placement http://127.0.0.1:8188 "
                 "when your existing ComfyUI is running there"),
        )
        raise generation_error(error, entry={'id': entry.id, 'engine': 'comfyui', 'mode': mode},
            fixes=readiness.fixes or [
                {'argv': ['astrid', 'generate', 'targets', '--placement', 'http://127.0.0.1:8188'],
                 'scope': 'read_only', 'details': {'guidance': readiness.recovery_command}}])

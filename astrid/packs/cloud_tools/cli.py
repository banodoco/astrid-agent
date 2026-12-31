"""The ``cloud_tools`` operator CLI: inspect, pin, emit, deploy and sync the pinned Modal worker.

Five subcommands, each reached as ``astrid cloud_tools <command>``:

    ``status``       read the deployed worker through the public Modal SDK only, and report the
                     resolved deployment pin beside the machine's ``deployment_pricing()``
                     reference; ``--seals`` adds the two build seals the deployed image reports
                     about itself (one CPU-only call, no GPU);
    ``pin``          record one approved deployment build (image, seals and price card) offline,
                     under ``resolve_runtime_data_root()/deployments`` only; ``deploy`` never
                     auto-pins;
    ``emit-overlay`` compile a resolved requirements plan into an overlay document, offline;
    ``deploy``       print (``--dry-run``) or run the one ``modal deploy`` command for this pack,
                     then report the deployed image, its build identity and its own two seals — or
                     fail ``seals_unavailable``: a deployment whose seals cannot be read is deployed
                     but unverified, and never reported as done;
    ``sync-models``  print (``--dry-run``) or invoke the CPU-only model sync, and report its digests.

Every subcommand is offline or read-only unless it is asked to act, ``--json`` prints one stable
envelope on stdout with diagnostics on stderr, and no output ever carries a credential: the token
pair is resolved by the pack's one resolver (shared ``astrid.env``, the process environment, then a
Modal profile), handed privately to the SDK client and to the ``modal deploy`` subprocess, and only
its presence and the account digest it binds are ever reported. No subcommand issues, reads or widens
a paid call approval — approving a paid call stays the host's job (Plan 133 custody separation),
which is why there is no ``approve-paid-call`` here.

No subcommand waits on a deployed call indefinitely either: ``deployed_seals`` and
``sync_models_remote`` spawn the call and read it back under ``CHECK_DEADLINE_S``, so a deployment
whose container crash-loops — a broken ``protobuf`` import, say — is reported in seconds rather than
waited on for as long as the provider keeps the call alive. A client that stops waiting has not
stopped the deployment, and every such refusal says so.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

from astrid.core.generation.placement import PRICE_CARD_FIELDS, compare_pricing
from astrid.packs.cloud_tools import deployment_registry, reference_pricing, transport
from astrid.packs.cloud_tools.overlay import (
    OverlayRefusal,
    load_overlay,
    overlay_code_digest,
    overlay_from_requirements_plan,
    overlay_full_digest,
)
from astrid.packs.cloud_tools.transport import SKILL, install_hint

#: The pinned worker module imports the pinned Modal SDK at module scope, so a machine without the
#: ``dev`` extra cannot import it. The CLI must still parse its arguments and refuse in words, so
#: this import is optional and every name below falls back to the literal the worker declares.
try:
    from astrid.packs.cloud_tools import modal_worker
except ModuleNotFoundError as exc:  # pragma: no cover - needs the interpreter to lack the SDK
    if exc.name != "modal":
        raise
    modal_worker = None  # type: ignore[assignment]

#: The literals ``modal_worker`` declares for the names the CLI derives from it. A test keeps this
#: table equal to the worker module, so a machine without the SDK still refuses in the worker's own
#: words and the SDK-free CLI never drifts from the code that ships.
WORKER_FALLBACK: dict[str, Any] = {
    "APP_NAME": "astrid-cloud-tools",
    "JOB_FUNCTION": "run_job",
    "CHECK_FUNCTION": "check_job",
    "SYNC_FUNCTION": "sync_models",
    "VOLUME": "astrid-r18-h3av-weights",
    "OVERLAY_ENV": "ASTRID_MODAL_OVERLAY",
    "CHECK_DEADLINE_S": 600,
}


def _worker_name(attribute: str) -> str:
    """One worker constant, read from ``modal_worker`` when it imported, else its literal."""
    if modal_worker is not None:
        return getattr(modal_worker, attribute)
    return WORKER_FALLBACK[attribute]


#: The pinned app and environment, read from the worker module so the CLI cannot drift from it.
DEFAULT_APP = _worker_name("APP_NAME")
DEFAULT_ENVIRONMENT = "main"
JOB_FUNCTION = _worker_name("JOB_FUNCTION")
CHECK_FUNCTION = _worker_name("CHECK_FUNCTION")
SYNC_FUNCTION = _worker_name("SYNC_FUNCTION")
CACHE_VOLUME = _worker_name("VOLUME")
#: The variable the worker's image reads to decide which overlay it bakes, at ``modal deploy`` time.
OVERLAY_ENV = _worker_name("OVERLAY_ENV")
#: The host's own deadline for one deployed call, declared beside the function it bounds and read
#: from there. A crash-looping deployment never answers, and no provider-side timeout saves the
#: operator from waiting for it: every call this CLI makes is spawned and then bounded here.
CHECK_DEADLINE_S = _worker_name("CHECK_DEADLINE_S")
#: The one file ``modal deploy`` is pointed at.
WORKER = (Path(modal_worker.__file__).resolve() if modal_worker is not None
          else Path(__file__).resolve().parent / "modal_worker.py")

#: The pack's own ``generation.machine`` entry, loaded by path exactly as the registry loads it,
#: so ``status`` reports the pricing of the same shipped pin every submission is validated against.
MACHINE = Path(__file__).resolve().parent / "extensions" / "generation.machine" / "machine.py"
#: The deployed functions ``status`` reports, in the order a reader checks them.
FUNCTIONS = (JOB_FUNCTION, CHECK_FUNCTION, SYNC_FUNCTION)
#: A volume listing is a diagnostic, not an inventory: it is capped and never fails the command.
VOLUME_ENTRY_LIMIT = 50
#: The refusal codes a read-only ``status`` still answers in full: it reports the resolved pin and
#: its price from the pack's own source, so neither a missing SDK nor a missing token pair hides the
#: one question the cold-start path asks first ("is this pin priced?").
OFFLINE_STATUS_CODES = frozenset({"sdk_unavailable", "credentials_missing", "credentials_partial",
                                  "credentials_config"})
TOKEN_ID_ENV = transport.TOKEN_ID_ENV
TOKEN_SECRET_ENV = transport.TOKEN_SECRET_ENV

EXIT_OK = 0
EXIT_FAILED = 1
#: A read-only ``status`` that finds nothing to inspect, and argparse's own usage code.
EXIT_NOT_DEPLOYED = 2
EXIT_USAGE = 2


class CliRefusal(ValueError):
    """The command cannot run as asked, and the reason is the caller's to fix.

    ``code`` is the stable name the ``--json`` envelope and the stderr line carry.
    """

    def __init__(self, message: str, *, code: str = "refused") -> None:
        super().__init__(message)
        self.code = code


# -- the shared envelope ---------------------------------------------------------------------------


def _fail(command: str, code: str, message: str, *, as_json: bool, exit_code: int,
          pricing: Mapping[str, Any] | None = None,
          pin: Mapping[str, Any] | None = None) -> int:
    """Report one refusal: the envelope on stdout under ``--json``, one line on stderr otherwise.

    ``pricing`` and ``pin`` ride beside the error so a read-only ``status`` still answers
    "is this pin priced, and does it match the reference?" before any credential is configured.
    """
    if as_json:
        payload: dict[str, Any] = {"ok": False, "command": command,
                                   "error": {"code": code, "message": message}}
        if pricing is not None:
            payload["pricing"] = pricing
        if pin is not None:
            payload["pin"] = pin
        print(json.dumps(payload, sort_keys=True))
    else:
        print(f"error {code}: {message}", file=sys.stderr)
    return exit_code


def _succeed(payload: Mapping[str, Any], *, as_json: bool, human: str) -> int:
    """Report one success: the envelope on stdout under ``--json``, the summary otherwise."""
    if as_json:
        print(json.dumps(payload, sort_keys=True))
    else:
        print(human)
    return EXIT_OK


def _plain(value: Any) -> Any:
    """One SDK value as JSON: tuples (an SDK range) become lists, everything else is left alone."""
    return list(value) if isinstance(value, tuple) else value


def _overlay_summary(overlay: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The overlay as a command reports it: its name and its two digests, never a third opinion."""
    if overlay is None:
        return None
    return {"name": overlay["name"], "code_digest": overlay_code_digest(overlay),
            "full_digest": overlay_full_digest(overlay),
            "custom_nodes": [node["name"] for node in overlay["custom_nodes"]],
            "models": [model["dest"] for model in overlay["models"]]}


# -- the SDK client --------------------------------------------------------------------------------


def _modal():
    """The pinned Modal SDK, refused in the pack's own words, with the one line that installs it."""
    try:
        import modal
        import modal.exception
    except ImportError as exc:  # pragma: no cover - depends on the interpreter
        raise CliRefusal(
            f"the Modal SDK is not installed; run {install_hint()}", code="sdk_unavailable") from exc
    return modal


def _credentials() -> tuple[str, str]:
    """The one Modal token pair every command uses, resolved by the pack's shared resolver.

    The resolver reads the shared ``astrid.env``, then the process environment, then an explicitly
    selected ``.modal.toml`` profile, and never mixes the two halves of a pair. The value is only
    ever handed to an SDK client or a deploy subprocess, so it is never echoed anywhere.
    """
    try:
        return transport.resolve_credentials()
    except transport.CredentialRefusal as exc:
        raise CliRefusal(f"{exc} (see {SKILL})", code=exc.code) from exc


def _client(modal: Any, credentials: tuple[str, str] | None = None):
    """One SDK client for this command, on the pair this command resolved or the shared one."""
    token_id, token_secret = credentials if credentials is not None else _credentials()
    return modal.Client.from_credentials(token_id, token_secret)


def _bounded(function: Any, payload: Any) -> Any:
    """One deployed call, spawned and then awaited under the host's own deadline.

    ``Function.remote`` waits as long as the provider keeps the call alive: a container that
    crash-loops on import never answers, and the operator's shell waits with it. ``spawn`` returns a
    call handle immediately, so the wait is the host's (``CHECK_DEADLINE_S``) and a call that
    outlives it is reported instead of waited on.

    Nothing here stops the call: a client that stops waiting has not stopped the deployment, and no
    caller may describe it as though it had.
    """
    call = function.spawn(payload)
    return call.get(timeout=CHECK_DEADLINE_S)


def _is_timeout(exc: BaseException) -> bool:
    """Whether ``exc`` is a wait that ran out of time, from either side of the SDK boundary.

    The SDK raises its own ``TimeoutError`` family — a poll that ran out, an expired output — and
    ``concurrent.futures`` raises the builtin one. Both mean the same thing: the *client* stopped
    waiting, which says nothing about the call, and every refusal built from them says so.
    """
    import modal.exception

    return isinstance(exc, (TimeoutError, modal.exception.TimeoutError))


def _provider_binding() -> dict[str, Any]:
    """What the paid-call binding looks like from here: presence, never a value.

    ``provider_account_ref`` is the digest an approval names, so it is safe to report; the token id
    and the token secret are not, and only their presence is ever stated.
    """
    return transport.credential_report()


@lru_cache(maxsize=1)
def _machine() -> Any:
    """The pack's ``generation.machine`` module, imported once, read-only, from its own file."""
    spec = importlib.util.spec_from_file_location("_astrid_cloud_tools_machine", MACHINE)
    if spec is None or spec.loader is None:  # pragma: no cover - the file ships with the pack
        raise CliRefusal(f"the machine entry {MACHINE} is not importable", code="machine_unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def deployment_pricing() -> dict[str, Any]:
    """The machine's own reference price for the shipped pin: unpriced stays ``None``, never zero.

    The reference is pack source (``astrid.packs.cloud_tools.reference_pricing``), so an
    edited runtime-data-root ``price_card`` cannot lower it; the pin's own card is the other
    operand the spend boundary compares it against.
    """
    return _machine().deployment_pricing()


# -- the resolved deployment pin -------------------------------------------------------------------


def _selected_profile(profile: str | None) -> str | None:
    """The profile to report: the one asked for, else the one the environment names, else none."""
    if profile is not None:
        return profile
    named = str(os.environ.get(deployment_registry.PROFILE_ENV, "")).strip()
    return named or None


def pin_report(profile: str | None = None, *,
               reference: Mapping[str, Any] | None = None,
               data_root: str | Path | None = None) -> dict[str, Any]:
    """The resolved deployment pin, beside the pack-shipped reference for its own GPU.

    An unpinned profile is reported honestly (``pinned: false`` with the reason), never as a
    zero. A pinned profile renders its operator-recorded ``price_card`` side by side with the
    pack's reference price for the GPU *this profile* pins and flags any divergence; a reference
    with no entry for that GPU is reported as a gap, never silently trusted.
    """
    selected = _selected_profile(profile)
    if selected is None:
        reference = deployment_pricing() if reference is None else reference
        return {"pinned": False, "profile": None, "reference": reference,
                "reason": f"no deployment profile selected (set {deployment_registry.PROFILE_ENV})"}
    try:
        record = deployment_registry.select(selected, data_root=data_root)
        document = deployment_registry.read_document(selected, data_root=data_root)
        # The reference is pack source priced for the GPU this record pins, never the machine's
        # environment-resolved profile: ``--profile`` alone decides which profile is reported.
        if reference is None:
            reference = reference_pricing.reference_summary(
                record["gpu"], max_run_seconds=record["max_run_seconds"])
    except (deployment_registry.DeploymentPinRefused, UnicodeDecodeError) as exc:
        reason = "deployment profile must be UTF-8" if isinstance(exc, UnicodeDecodeError) else str(exc)
        return {"pinned": False, "profile": selected, "reason": reason,
                "reference": reference_pricing.unpriced_summary() if reference is None else reference}
    entry = document["deployments"][deployment_registry.identity_key(record["build_identity"])]
    price_card = {name: record[name] for name in PRICE_CARD_FIELDS}
    report = {"pinned": True, "profile": selected, "image_id": record["image_id"],
              "gpu": record["gpu"], "build_identity": record["build_identity"],
              "source": entry["source"], "price_card": price_card, "reference": reference}
    try:
        report["surface"] = compare_pricing(
            profile=selected, gpu=record["gpu"], source=entry["source"], pinned_price_card=price_card,
            reference=reference, max_run_seconds=record["max_run_seconds"]).as_dict()
    except ValueError as exc:
        report["surface"] = {"profile": selected, "gpu": record["gpu"], "source": entry["source"],
                             "reference_missing": str(exc)}
    return report


# -- status ----------------------------------------------------------------------------------------


def _function_report(modal: Any, client: Any, app: str, environment: str,
                     name: str) -> dict[str, Any] | None:
    """One deployed function's own limits, or ``None`` when the app does not hold it."""
    try:
        info = modal.Function.from_name(app, name, environment_name=environment,
                                        client=client).info(refresh=True)
    except modal.exception.NotFoundError:
        return None
    return {
        "image_id": info.image_info.image_id,
        "gpus": [[kind, count] for kind, count in info.gpus],
        "cpu": _plain(info.cpu),
        "memory_mib": _plain(info.memory_mib),
        "timeout": info.timeout,
        "max_retries": info.max_retries,
        "volumes": sorted(info.volumes),
    }


def _autoscaler_report(modal: Any, client: Any, app: str, environment: str,
                       name: str) -> dict[str, Any] | None:
    """The autoscaler settings an operator set, or why the SDK would not state them."""
    try:
        settings = modal.Function.from_name(
            app, name, environment_name=environment, client=client).autoscaler.settings()
    except Exception as exc:  # noqa: BLE001 - a missing setting is reported, never a failure
        return {"unavailable": f"{type(exc).__name__}: {exc}"}
    return {"min_containers": settings.min_containers, "max_containers": settings.max_containers,
            "scaledown_window": settings.scaledown_window,
            "buffer_containers": settings.buffer_containers}


def _volume_report(modal: Any, client: Any, environment: str) -> dict[str, Any]:
    """The model cache volume as the public SDK reports it, capped, and never fatal."""
    report: dict[str, Any] = {"name": CACHE_VOLUME, "listed": False, "entries": [],
                              "truncated": False}
    try:
        entries = list(modal.Volume.from_name(
            CACHE_VOLUME, environment_name=environment, client=client).listdir("/", recursive=False))
    except Exception as exc:  # noqa: BLE001 - an unavailable listing is reported, never a failure
        report["reason"] = f"{type(exc).__name__}: {exc}"
        return report
    report["listed"] = True
    report["truncated"] = len(entries) > VOLUME_ENTRY_LIMIT
    report["entries"] = [{"path": str(entry.path), "size": int(entry.size)}
                         for entry in entries[:VOLUME_ENTRY_LIMIT]]
    return report


def _status(args: argparse.Namespace) -> int:
    app, environment = args.app, args.env
    if args.quote_pin is not None:
        # A local price review must never open the provider, even if the
        # operator changed profiles or edited the same profile in place.
        try:
            pin = deployment_registry.quote_pin()
            if pin["profile"] != args.profile or pin["quote_pin"] != args.quote_pin:
                raise ValueError("quote no longer matches the selected deployment")
        except (OSError, ValueError):
            return _fail("status", "quote_pin_changed",
                         "The selected deployment or price changed or is unavailable. Re-quote before approval.",
                         as_json=args.json, exit_code=EXIT_FAILED)
        return _succeed({"ok": True, "command": "status", "local_only": True, "pin": pin,
                         "pricing": pin["reference"]}, as_json=args.json, human=_pin_human(pin))
    pin = pin_report(args.profile)
    if pin["profile"] is not None and not pin["pinned"]:
        return _fail("status", "invalid_profile", pin["reason"], as_json=args.json,
                     exit_code=EXIT_FAILED, pricing=pin["reference"], pin=pin)
    try:
        modal = _modal()
        client = _client(modal)
    except CliRefusal as exc:
        if exc.code not in OFFLINE_STATUS_CODES:
            raise
        # The same offline pin report either way: a machine with no SDK or no token pair still
        # answers whether this deployment is priced, and what to run to reach the rest.
        return _fail("status", exc.code, str(exc), as_json=args.json,
                     exit_code=EXIT_FAILED, pricing=pin["reference"], pin=pin)
    functions: dict[str, Any] = {}
    notes: list[str] = []
    for name in FUNCTIONS:
        report = _function_report(modal, client, app, environment, name)
        if report is None:
            notes.append(f"{name} is not deployed in {app}/{environment}")
        else:
            functions[name] = report
    if JOB_FUNCTION not in functions:
        return _fail("status", "not_deployed",
                     f"{app}/{environment} holds no deployed {JOB_FUNCTION}; deploy it with "
                     f"`astrid cloud_tools deploy -e {environment}` (see {SKILL})",
                     as_json=args.json, exit_code=EXIT_NOT_DEPLOYED)
    run_job = functions[JOB_FUNCTION]
    payload = {"ok": True, "command": "status", "app": app, "environment": environment,
               "deployed": True, "image_id": run_job["image_id"], "gpus": run_job["gpus"],
               "cpu": run_job["cpu"], "memory_mib": run_job["memory_mib"],
               "timeout": run_job["timeout"],
               "autoscaler": _autoscaler_report(modal, client, app, environment, JOB_FUNCTION),
               "functions": functions, "volume": _volume_report(modal, client, environment),
               "credentials": _provider_binding(), "pricing": pin["reference"],
               "pin": pin, "notes": notes}
    if args.seals:
        payload["seals"] = _seals_or_reason(app, environment, client)
    return _succeed(payload, as_json=args.json, human=_status_human(payload))


def _status_human(payload: Mapping[str, Any]) -> str:
    """One short block: what is deployed, its own limits, and what could not be read."""
    autoscaler = payload["autoscaler"] or {}
    volume = payload["volume"]
    listing = (f"{len(volume['entries'])} entries" if volume["listed"]
               else f"unlisted ({volume.get('reason')})")
    lines = [
        f"app {payload['app']} environment {payload['environment']}: deployed",
        f"  image_id {payload['image_id']}  gpus {payload['gpus']}  timeout {payload['timeout']}s",
        f"  autoscaler min {autoscaler.get('min_containers')} max {autoscaler.get('max_containers')}"
        f" scaledown {autoscaler.get('scaledown_window')}s",
        f"  volume {volume['name']}: {listing}",
        f"  {_pricing_human(payload['pricing'])}",
        f"  {_pin_human(payload.get('pin'))}",
        f"  token id {payload['credentials']['token_id']},"
        f" token secret {payload['credentials']['token_secret']}",
    ]
    if "seals" in payload:
        lines.append(f"  {_seals_human(payload['seals'])}")
    return "\n".join(lines + [f"  note: {note}" for note in payload["notes"]])


def _seals_human(seals: Mapping[str, Any]) -> str:
    """One line: the two seals the deployed image reported about itself, or why it reported none."""
    if "unavailable" in seals:
        return f"seals: unread ({seals['unavailable']})"
    return (f"seals: manifest {seals['baked_manifest_sha256']}"
            f" object_info {seals['object_info_sha256']}")


def _seals_or_reason(app: str, environment: str, client: Any) -> dict[str, Any]:
    """The deployed image's own seals, or the reason it did not report them.

    Reading them is a receipt, not a prerequisite: a deployment that cannot answer is reported as
    unread, never as a seal this host made up.
    """
    try:
        return deployed_seals(app, environment, client=client)
    except Exception as exc:  # noqa: BLE001 - an unread receipt never fails the command that asked
        return {"unavailable": f"{type(exc).__name__}: {exc}"}


def _pricing_human(pricing: Mapping[str, Any]) -> str:
    """One line: the pin's price, or the honest statement that no price is pinned yet."""
    if not pricing["priced"]:
        return "pricing: unpriced (operator pin required)"
    return (f"conservative ceiling ${pricing['conservative_ceiling_usd']:.6f}"
            f" for <={pricing['max_run_seconds']}s")


def _pin_human(pin: Mapping[str, Any] | None) -> str:
    """One line: the resolved pin beside the reference, or the honest unpinned statement."""
    if not pin or not pin.get("pinned"):
        reason = (pin or {}).get("reason", "no profile selected")
        return f"pin: unpinned ({reason})"
    surface = pin.get("surface") or {}
    if "reference_missing" in surface:
        return (f"pin {pin['profile']}: image {pin['image_id']} gpu {pin['gpu']} — "
                f"reference missing, refusing (source {pin['source']})")
    diverges = " DIVERGES" if surface.get("diverges") else ""
    return (f"pin {pin['profile']}: image {pin['image_id']} gpu {pin['gpu']} — "
            f"pinned {surface['pinned_usd_micros']} vs reference {surface['reference_usd_micros']}"
            f" micros{diverges} (source {pin['source']})")


# -- emit-overlay ----------------------------------------------------------------------------------


def _read_document(source: str) -> Any:
    """One JSON document: a file path, or ``-`` for standard input."""
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    except OSError as exc:
        raise CliRefusal(f"cannot read the plan at {source!r}: {exc}",
                         code="invalid_plan") from exc
    try:
        return json.loads(text)
    except ValueError as exc:
        raise CliRefusal(f"the plan at {source!r} is not JSON: {exc}", code="invalid_plan") from exc


def _requirements_plan(document: Any) -> Mapping[str, Any]:
    """The Plan 90 plan inside *document*: the plan itself, or the requirements envelope's ``plan``."""
    if isinstance(document, Mapping) and isinstance(document.get("plan"), Mapping):
        return document["plan"]
    if not isinstance(document, Mapping):
        raise CliRefusal(f"a requirements plan must be an object: {document!r}", code="invalid_plan")
    return document


def _plan_name(name: str | None, plan: Mapping[str, Any]) -> str:
    """The overlay name: the one asked for, else the plan's own, else the honest placeholder."""
    declared = plan.get("name")
    if name:
        return name
    return declared if isinstance(declared, str) and declared.strip() else "overlay"


def _emit_overlay(args: argparse.Namespace) -> int:
    try:
        plan = _requirements_plan(_read_document(args.plan))
        overlay = overlay_from_requirements_plan(plan, name=_plan_name(args.name, plan))
    except OverlayRefusal as exc:
        return _fail("emit-overlay", "invalid_plan", str(exc), as_json=args.json,
                     exit_code=EXIT_FAILED)
    code_digest, full_digest = overlay_code_digest(overlay), overlay_full_digest(overlay)
    rendered = json.dumps(overlay, indent=2, sort_keys=True) + "\n"
    written: str | None = None
    if args.out is not None:
        target = Path(args.out)
        if target.exists() and not args.replace:
            return _fail("emit-overlay", "exists", f"{target} exists; pass --replace to overwrite it",
                         as_json=args.json, exit_code=EXIT_FAILED)
        try:
            target.write_text(rendered, encoding="utf-8")
        except OSError as exc:
            return _fail("emit-overlay", "write_failed", f"cannot write {target}: {exc}",
                         as_json=args.json, exit_code=EXIT_FAILED)
        written = str(target)
    if args.json:
        print(json.dumps({"ok": True, "command": "emit-overlay", "name": overlay["name"],
                          "code_digest": code_digest, "full_digest": full_digest, "out": written,
                          "overlay": overlay}, sort_keys=True))
        return EXIT_OK
    if written is None:
        sys.stdout.write(rendered)
    print(f"code_digest: {code_digest}", file=sys.stderr)
    print(f"full_digest: {full_digest}", file=sys.stderr)
    return EXIT_OK


# -- deploy ----------------------------------------------------------------------------------------


def deploy_argv(worker: Path, environment: str) -> list[str]:
    """The exact ``modal deploy`` command this pack runs: one environment, one worker file."""
    return ["modal", "deploy", "-e", environment, str(worker)]


def deploy_environment(source: str | None,
                       credentials: tuple[str, str] | None = None) -> dict[str, str]:
    """This process's environment, with the overlay variable set and the resolved token pair.

    ``modal deploy`` is its own process with its own credential lookup, so the pair this command
    resolved travels with it explicitly: the deploy and the inspection that follows it then target
    the same Modal account, instead of the deploy succeeding somewhere else and the inspection
    failing afterwards. The pair only ever enters this mapping; nothing prints it.
    """
    environment = dict(os.environ)
    environment.pop(OVERLAY_ENV, None)
    if source is not None:
        environment[OVERLAY_ENV] = source
    if credentials is not None:
        environment[TOKEN_ID_ENV], environment[TOKEN_SECRET_ENV] = credentials
    return environment


def run_deploy(command: Sequence[str], environment: Mapping[str, str]) -> int:
    """Run one ``modal deploy`` command and return its status.

    The overlay travels as ``ASTRID_MODAL_OVERLAY``, which the worker's image reads at build time,
    and the token pair this command resolved travels beside it.
    """
    return subprocess.run(list(command), env=dict(environment), stdout=sys.stderr, check=False).returncode


def deployed_seals(app: str, environment: str, *, client: Any = None) -> dict[str, Any]:
    """Read the two build seals back from the deployed image, through its own CPU-only preflight.

    The seals live in the deployed image — the digest of its baked engine manifest and of the
    projection it sealed — so the image is asked about itself, with an empty job that names no graph
    and holds no GPU. Nothing is derived here: a pin records what the image reported, and a function
    or app id is never taken for an image id.

    The call is spawned and then bounded by the host's own deadline: a deployment that crash-loops
    on import never answers, and a read-only receipt must not hang the command that asked for it.
    """
    modal = _modal()
    worker = modal_worker
    if worker is None:  # pragma: no cover - the SDK imported, so the worker module imports with it
        raise CliRefusal(f"the Modal SDK is not installed; run {install_hint()}", code="sdk_unavailable")
    function = modal.Function.from_name(app, CHECK_FUNCTION, environment_name=environment,
                                        client=client if client is not None else _client(modal))
    try:
        report = _bounded(function, b"{}")
    except Exception as exc:  # noqa: BLE001 - an unreadable receipt is refused in these words
        if not _is_timeout(exc):
            raise
        raise CliRefusal(
            f"the deployed CPU preflight at {app}/{environment} did not answer within "
            f"{CHECK_DEADLINE_S:.0f}s, so its seals were not read back; the deployment may still be "
            "running the call", code="check_timeout") from exc
    decoded = report.decode("utf-8") if isinstance(report, bytes) else report
    try:
        document = json.loads(decoded)
    except (TypeError, ValueError) as exc:
        raise CliRefusal(f"the deployment's check report is not JSON: {exc}",
                         code="invalid_report") from exc
    return worker.report_seals(document)


def _deploy_seals(app: str, environment: str, client: Any, image_id: str) -> dict[str, str]:
    """The two build seals a successful deploy must read back, or refuse in ``seals_unavailable``.

    A deploy that cannot state them is *deployed but unverified*: the image is there, its identity
    is unknown, and it must not be pinned. The refusal names the app, the environment and the image
    id it is about, and never claims a rollback this command did not perform — nothing was undone,
    and the deployment is still running.
    """
    reason: str | None = None
    try:
        seals = deployed_seals(app, environment, client=client)
    except Exception as exc:  # noqa: BLE001 - every failure is the same refusal, in the same words
        reason = f"{type(exc).__name__}: {exc}"
    else:
        missing = sorted(name for name, value in seals.items() if value is None)
        if missing:
            reason = f"its own report states no {', '.join(missing)}"
        else:
            return seals
    raise CliRefusal(
        f"{app}/{environment} is deployed as image {image_id}, but its build seals could not be "
        f"read: {reason}. deployed but unverified; do not pin", code="seals_unavailable")


def _deploy(args: argparse.Namespace) -> int:
    environment_name = args.env
    # No overlay named is a real deployment: the image is then exactly the recipe's.
    overlay = load_overlay(args.overlay) if args.overlay is not None else None
    command = deploy_argv(WORKER, environment_name)
    payload = {"ok": True, "command": "deploy", "app": DEFAULT_APP, "environment": environment_name,
               "image_id": None, "overlay_name": overlay["name"] if overlay else None,
               "code_digest": overlay_code_digest(overlay) if overlay else None,
               "full_digest": overlay_full_digest(overlay) if overlay else None,
               "build_identity": _build_identity(overlay), "seals": None, "autoscaler": None}
    if args.dry_run:
        payload |= {"dry_run": True, "argv": command,
                    "env": {OVERLAY_ENV: args.overlay} if args.overlay is not None else {}}
        lines = [shlex.join(command)]
        if args.overlay is not None:
            lines.append(f"{OVERLAY_ENV}={args.overlay}")
        if overlay is not None:
            lines.append(f"overlay {overlay['name']} code_digest {payload['code_digest']}"
                         f" full_digest {payload['full_digest']}")
        if payload["build_identity"] is not None:
            lines.append(f"build identity {json.dumps(payload['build_identity'], sort_keys=True)}")
        lines.append("dry run: nothing was deployed")
        return _succeed(payload, as_json=args.json, human="\n".join(lines))
    # The SDK and the token pair are resolved before the deploy runs at all: the deploy subprocess
    # and the inspection below then use the same account, and a machine missing either is told
    # before anything is built, uploaded or spent.
    modal = _modal()
    credentials = _credentials()
    status = run_deploy(command, deploy_environment(args.overlay, credentials))
    if status != 0:
        return _fail("deploy", "deploy_failed",
                     f"{shlex.join(command)} exited {status}; nothing was inspected",
                     as_json=args.json, exit_code=EXIT_FAILED)
    client = _client(modal, credentials)
    report = _function_report(modal, client, DEFAULT_APP, environment_name, JOB_FUNCTION)
    if report is None:
        return _fail("deploy", "not_deployed",
                     f"the deploy reported success but {DEFAULT_APP}/{environment_name} holds no"
                     f" {JOB_FUNCTION}", as_json=args.json, exit_code=EXIT_FAILED)
    payload["image_id"] = report["image_id"]
    payload["credentials"] = _provider_binding()
    # A deploy reports success only once the image it deployed has stated its own two seals: a
    # receipt this host cannot read is a deployment nobody may pin, not a deployment to report as
    # done. (``_seals_or_reason`` — best effort, for the informational ``status`` — is deliberately
    # not used here.)
    try:
        payload["seals"] = _deploy_seals(DEFAULT_APP, environment_name, client, report["image_id"])
    except CliRefusal as exc:
        return _fail("deploy", exc.code, str(exc), as_json=args.json, exit_code=EXIT_FAILED)
    payload["autoscaler"] = _autoscaler_report(modal, client, DEFAULT_APP, environment_name,
                                               JOB_FUNCTION)
    human = (f"deployed {DEFAULT_APP}/{environment_name} image {report['image_id']}\n"
             f"  {_seals_human(payload['seals'])}")
    return _succeed(payload, as_json=args.json, human=human)


def _build_identity(overlay: Mapping[str, Any] | None) -> dict[str, str] | None:
    """The build identity this deploy seals, read from the worker module that renders the image.

    ``base_engine_revision`` and ``overlay_code_digest`` are what a pin is filed under, and a base
    deploy has one too (its ``overlay_code_digest`` is the identity of the recipe's own nodes). An
    interpreter without the SDK can still print the command, so an unimportable worker module is
    reported as no identity rather than a made-up one.
    """
    if modal_worker is None:
        return None
    recipe = modal_worker.image_recipe()
    return modal_worker.image_build_identity(recipe, overlay)


# -- pin -------------------------------------------------------------------------------------------


def _pin_document(args: argparse.Namespace, profile: str, path: Path) -> dict[str, Any]:
    """The profile document ``pin`` writes: the new build merged into the profile's existing builds."""
    if args.replace:
        document = _pin_header(args, profile)
    else:
        try:
            document = deployment_registry.read_document(profile)
        except deployment_registry.DeploymentPinRefused:
            if path.exists():
                # A malformed profile on disk is the operator's to see, never silently replaced.
                raise
            document = _pin_header(args, profile)
    document["deployments"][deployment_registry.identity_key(args.identity)] = args.entry
    return document


def _pin_header(args: argparse.Namespace, profile: str) -> dict[str, Any]:
    """One profile document's deployment-wide header, before its builds are filed."""
    return {"schema": deployment_registry.SCHEMA, "profile": profile, "app": args.app,
            "environment": args.env, "function": args.function, "cache_volume": args.cache_volume,
            "max_run_seconds": args.max_run_seconds, "deployments": {}}


def _pin(args: argparse.Namespace) -> int:
    try:
        path = deployment_registry.profile_path(args.profile)
        identity = deployment_registry.build_identity(
            base_engine_revision=args.base_engine_revision, recipe=args.recipe,
            overlay_code_digest=args.overlay_code_digest, gpu=args.gpu)
    except deployment_registry.DeploymentPinRefused as exc:
        return _fail("pin", "invalid_profile", str(exc), as_json=args.json, exit_code=EXIT_USAGE)
    approved_at = args.approved_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    args.identity = identity
    args.entry = {
        "build_identity": identity, "image_id": args.image_id,
        "baked_manifest_sha256": args.baked_manifest_sha256,
        "object_info_sha256": args.object_info_sha256,
        "price_card": {"usd_micros_per_second": args.usd_micros_per_second,
                       "setup_usd_micros": args.setup_usd_micros,
                       "storage_usd_micros": args.storage_usd_micros,
                       "transfer_usd_micros": args.transfer_usd_micros},
        "approved_at": approved_at,
        "source": args.source or f"astrid cloud_tools pin --profile {args.profile}",
    }
    try:
        document = _pin_document(args, args.profile, path)
    except deployment_registry.DeploymentPinRefused as exc:
        return _fail("pin", "invalid_profile", str(exc), as_json=args.json, exit_code=EXIT_FAILED)
    rendered = json.dumps(document, indent=2, sort_keys=True) + "\n"
    payload = {"ok": True, "command": "pin", "profile": args.profile, "path": str(path),
               "dry_run": bool(args.dry_run), "image_id": args.image_id,
               "build_identity": identity, "price_card": args.entry["price_card"],
               "source": args.entry["source"], "document": document}
    if args.dry_run:
        return _succeed(payload, as_json=args.json,
                        human=f"dry run: would record profile {args.profile} at {path}")
    # The registry is the only path written, and it is validated by reading it back: a document
    # that is not a valid pin restores whatever was there and refuses.
    path.parent.mkdir(parents=True, exist_ok=True)
    prior = path.read_bytes() if path.exists() else None
    try:
        path.write_text(rendered, encoding="utf-8")
        deployment_registry.read_document(args.profile)
    except (deployment_registry.DeploymentPinRefused, OSError) as exc:
        if prior is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(prior)
        return _fail("pin", "invalid_pin", str(exc), as_json=args.json, exit_code=EXIT_FAILED)
    payload["written"] = True
    return _succeed(payload, as_json=args.json,
                    human=f"recorded profile {args.profile} at {path}")


# -- sync-models -----------------------------------------------------------------------------------


def sync_models_remote(app: str, environment: str, overlay_json: str) -> bytes:
    """Invoke the CPU-only ``sync_models`` on the deployed app and return the worker's own bytes.

    The call is spawned and then bounded by the host's own deadline. A client that stops waiting has
    not stopped the sync, so the refusal says exactly that: the container may still be fetching and
    publishing into the volume, and the report — not the client — is what says what moved.
    """
    modal = _modal()
    function = modal.Function.from_name(app, SYNC_FUNCTION, environment_name=environment,
                                        client=_client(modal))
    try:
        return _bounded(function, overlay_json)
    except Exception as exc:  # noqa: BLE001 - the sync's own failure is refused in these words
        if not _is_timeout(exc):
            raise
        raise CliRefusal(
            f"the deployed model sync at {app}/{environment} did not answer within "
            f"{CHECK_DEADLINE_S:.0f}s; it may still be fetching and publishing into the volume, so "
            "read its report before assuming anything did or did not move",
            code="sync_timeout") from exc


def _declared_models(overlay: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The models the sync verifies or fetches: one row per declared destination, in display order."""
    return [{"dest": model["dest"], "repo_id": model["repo_id"], "filename": model["filename"],
             "sha256": model["sha256"]} for model in overlay["models"]]


def _sync_models(args: argparse.Namespace) -> int:
    environment_name = args.env
    overlay = load_overlay(args.overlay)
    models = _declared_models(overlay)
    payload = {"ok": True, "command": "sync-models", "dry_run": bool(args.dry_run),
               "app": DEFAULT_APP, "environment": environment_name,
               "overlay_name": overlay["name"], "code_digest": overlay_code_digest(overlay),
               "full_digest": overlay_full_digest(overlay), "models": models, "report": None}
    if args.dry_run:
        human = "\n".join(
            [f"{model['dest']}  {model['repo_id']}  {model['filename']}  {model['sha256']}"
             for model in models] + ["dry run: nothing was fetched or verified"])
        return _succeed(payload, as_json=args.json, human=human)
    raw = sync_models_remote(DEFAULT_APP, environment_name, json.dumps(overlay, sort_keys=True))
    try:
        payload["report"] = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except (UnicodeDecodeError, ValueError) as exc:
        return _fail("sync-models", "invalid_report", f"the sync report is not JSON: {exc}",
                     as_json=args.json, exit_code=EXIT_FAILED)
    rows = payload["report"].get("models") if isinstance(payload["report"], Mapping) else None
    return _succeed(payload, as_json=args.json,
                    human=f"synced {overlay['name']}: {len(rows or models)} models")


# -- parser ----------------------------------------------------------------------------------------


def _add_json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true",
                        help="Print one stable JSON envelope on stdout.")


def build_parser() -> argparse.ArgumentParser:
    """The ``astrid cloud_tools`` parser: the five operator commands and nothing else."""
    parser = argparse.ArgumentParser(
        prog="astrid cloud_tools",
        description="Inspect, pin, emit, deploy and sync the pinned Modal worker of the `modal` machine.")
    commands = parser.add_subparsers(dest="command", required=True)

    status = commands.add_parser("status",
                                help="Read the deployed worker through the public Modal SDK.")
    status.add_argument("--app", default=DEFAULT_APP,
                        help=f"Deployed app name (default {DEFAULT_APP}).")
    status.add_argument("--env", default=DEFAULT_ENVIRONMENT,
                        help=f"Modal environment (default {DEFAULT_ENVIRONMENT}).")
    status.add_argument("--profile",
                        help="Report this allowlisted profile's resolved pin beside the pricing reference.")
    status.add_argument("--quote-pin", metavar="SHA256",
                        help="Review only the quoted --profile and prices offline. Refuse any change.")
    status.add_argument("--seals", action="store_true",
                        help="Also read the deployed image's own two build seals (one CPU-only call).")
    _add_json(status)
    status.set_defaults(handler=_status)

    emit = commands.add_parser(
        "emit-overlay", help="Compile a resolved requirements plan into an overlay, offline.")
    emit.add_argument("plan", help="Resolved Plan 90 plan JSON, or a requirements envelope with a plan.")
    emit.add_argument("--name", help="Overlay name; defaults to the plan's own name.")
    emit.add_argument("--out", type=Path, help="Write the overlay here instead of stdout.")
    emit.add_argument("--replace", action="store_true", help="Overwrite --out when it exists.")
    _add_json(emit)
    emit.set_defaults(handler=_emit_overlay)

    deploy = commands.add_parser("deploy", help="Print (--dry-run) or run this pack's modal deploy.")
    deploy.add_argument("--overlay", help="Overlay profile name, file path or JSON document to bake.")
    deploy.add_argument("--env", default=DEFAULT_ENVIRONMENT,
                        help=f"Modal environment (default {DEFAULT_ENVIRONMENT}).")
    deploy.add_argument("--dry-run", action="store_true",
                        help="Print the exact command and overlay identity; call nothing.")
    _add_json(deploy)
    deploy.set_defaults(handler=_deploy)

    sync = commands.add_parser(
        "sync-models", help="Print (--dry-run) or run the CPU-only model sync for one overlay.")
    sync.add_argument("--overlay", required=True,
                      help="Overlay profile name, file path or JSON document to sync.")
    sync.add_argument("--env", default=DEFAULT_ENVIRONMENT,
                      help=f"Modal environment (default {DEFAULT_ENVIRONMENT}).")
    sync.add_argument("--dry-run", action="store_true",
                      help="Print the models that would be verified or fetched; call nothing.")
    _add_json(sync)
    sync.set_defaults(handler=_sync_models)

    pin = commands.add_parser(
        "pin", help="Record one deployment build (image, seals, price card) in the data root.")
    pin.add_argument("--profile", required=True,
                     help="Opaque allowlisted profile name (^[a-z0-9][a-z0-9_-]{0,63}$).")
    pin.add_argument("--image-id", required=True, help="The approved Modal image_id.")
    pin.add_argument("--base-engine-revision", required=True, help="Pinned base engine revision.")
    pin.add_argument("--recipe", required=True, help="Pinned image recipe (e.g. linux-x86_64-cu130).")
    pin.add_argument("--overlay-code-digest", required=True,
                     help="The overlay's sealed image identity, 'sha256:<64 hex>'.")
    pin.add_argument("--gpu", required=True, help="The pinned GPU (e.g. L40S).")
    pin.add_argument("--baked-manifest-sha256", required=True,
                     help="The baked engine manifest digest, 'sha256:<64 hex>'.")
    pin.add_argument("--object-info-sha256", required=True,
                     help="The sealed object_info digest, 'sha256:<64 hex>'.")
    pin.add_argument("--usd-micros-per-second", type=int, required=True,
                     help="Approved per-second price in USD micros.")
    pin.add_argument("--setup-usd-micros", type=int, default=0, help="Approved setup price, USD micros.")
    pin.add_argument("--storage-usd-micros", type=int, default=0, help="Approved storage price, USD micros.")
    pin.add_argument("--transfer-usd-micros", type=int, default=0, help="Approved transfer price, USD micros.")
    pin.add_argument("--app", default=DEFAULT_APP, help=f"Deployed app name (default {DEFAULT_APP}).")
    pin.add_argument("--env", default=DEFAULT_ENVIRONMENT,
                     help=f"Modal environment (default {DEFAULT_ENVIRONMENT}).")
    pin.add_argument("--function", default=JOB_FUNCTION, help=f"Deployed function (default {JOB_FUNCTION}).")
    pin.add_argument("--cache-volume", default=CACHE_VOLUME, help="Model cache volume name.")
    pin.add_argument("--max-run-seconds", type=int, default=600, help="The pinned run limit, in seconds.")
    pin.add_argument("--source", help="Provenance recorded on the build; defaults to this exact command.")
    pin.add_argument("--approved-at", help="ISO-8601 approval time; defaults to now (UTC).")
    pin.add_argument("--replace", action="store_true",
                     help="Record a fresh profile document, dropping its other approved builds.")
    pin.add_argument("--dry-run", action="store_true",
                     help="Print the document that would be written; write nothing.")
    _add_json(pin)
    pin.set_defaults(handler=_pin)

    return parser


def main(argv: list[str] | None = None) -> int:
    """Run one ``astrid cloud_tools`` command and return its exit status."""
    args = build_parser().parse_args(sys.argv[1:] if argv is None else list(argv))
    as_json = getattr(args, "json", False)
    try:
        return int(args.handler(args))
    except OverlayRefusal as exc:
        return _fail(args.command, "invalid_overlay", str(exc), as_json=as_json,
                     exit_code=EXIT_FAILED)
    except CliRefusal as exc:
        return _fail(args.command, exc.code, str(exc), as_json=as_json, exit_code=EXIT_FAILED)

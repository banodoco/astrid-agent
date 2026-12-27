"""WS-3d: explicit, one-time owner enrollment of the RS1.5 custody home.

``astrid generate requirements-enroll`` is the only thing that creates the
custody home ``--apply`` runs in. It calls RS1.5's
``OperationHome.enroll(home_root, witness_root, issuer=current_issuer())``
and then writes one owner-only binding file under the Agent state home
(``ASTRID_HOME``, default ``~/.astrid``)::

    <state>/requirements-custody/binding.json
    <state>/requirements-custody/home-<epoch>/      (RS1.5 operation home)
    <state>/requirements-custody/witness-<epoch>/   (RS1.5 witness root)

The binding records the two roots, ``home_id``, ``home_epoch``, the Runtime
realm and actor of the verified handshake that enrolled it, and the issuer.
Apply never enrolls: until the binding exists it refuses
``custody_unavailable`` before contacting the Runtime or writing anything.

``open_home`` reads the binding with Runtime's owner-only check, requires the
live verified handshake's realm and actor to equal the recorded ones, and only
then calls ``OperationHome.open``. The session id is part of the context but
custody never stores or compares it.

Upgrade policy: the issuer identity measures the exact Agent and VibeComfy
admission/producer code bytes, so any upgrade makes the recorded issuer
differ. Apply then refuses ``untrusted_issuer`` and names the re-enrollment
command. ``--reenroll`` creates a new home and witness at the next epoch and
switches the binding to them. It never migrates, deletes or edits the old
home: operations recorded there are not carried forward.

Boundary (owner decision B): the home and binding are owner-only files of
this OS user. That keeps other users out; it does not protect against other
programs running as the same user, and nothing here claims it does.
"""
from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable

from astrid.core.env_vars import ASTRID_HOME

from .requirements_admission import (
    AuthenticatedContext,
    IssuerIdentity,
    boundary_status,
    current_issuer,
)
from .requirements_custody import (
    OperationHome,
    _atomic_write,
    _check_entry,
    _mkdir_private,
    _read,
    _write_new,
)
from .requirements_record import (
    RecordRefused,
    canonical,
    check_hex32,
    check_identifier,
    strict_loads,
)
from .requirements_resume import ApplyRefused

BINDING_SCHEMA = "astrid.requirements-custody-binding.draft1"
ENROLLMENT_SCHEMA = "astrid.requirements-custody-enrollment.draft1"
CUSTODY_DIRECTORY = "requirements-custody"
BINDING_NAME = "binding.json"
ENROLL_COMMAND = "astrid generate requirements-enroll"
REENROLL_COMMAND = ENROLL_COMMAND + " --reenroll"
BINDING_FIELDS = ("schema", "home_root", "witness_root", "home_id", "home_epoch",
                  "realm_id", "actor_id", "issuer")
_ISSUER_FIELDS = ("issuer_id", "issuer_role", "issuer_policy_version", "producer_adapter_identity")
_SMALL = 65_536
_UNTRUSTED = "custody_binding_untrusted"

# Fixed human text for every custody refusal this module names. Each says
# what was not done; none of them claims protection from same-user code.
REFUSAL_STEPS = {
    "custody_unavailable": (
        "Apply needs a custody home, and none is enrolled for this user. Run `" + ENROLL_COMMAND
        + "` once to create it, then run the same --apply DIGEST again. Nothing was written."),
    "untrusted_issuer": (
        "Astrid or VibeComfy changed since the custody home was enrolled, so apply cannot use it. "
        "Run `" + REENROLL_COMMAND + "` to enroll a new custody home for this version. Re-enrolling "
        "does not carry operations from the old home forward: finish or inspect those with the version "
        "that started them, or preview again and apply the new digest. Nothing was written."),
    "custody_context_mismatch": (
        "The connected Runtime realm or actor is not the one that enrolled the custody home. Connect "
        "to that workspace and run the same --apply DIGEST again. Nothing was written."),
    "custody_binding_untrusted": (
        "The custody binding is not an owner-only regular file, so apply will not trust it. Inspect "
        "it yourself; Astrid does not repair or replace it. Nothing was written."),
    "custody_binding_invalid": (
        "The custody binding is not a binding this Astrid recognizes. Inspect it yourself; Astrid "
        "does not repair or replace it. Nothing was written."),
    "custody_already_enrolled": (
        "A custody home is already enrolled for this user; nothing was changed. After an Astrid or "
        "VibeComfy upgrade, use `" + REENROLL_COMMAND + "`."),
    "reenroll_not_needed": (
        "The enrolled custody home still matches this Astrid and VibeComfy version, so it was kept "
        "and nothing was changed."),
    "home_already_provisioned": (
        "A custody home or witness already exists where enrollment would create one, without a "
        "binding that names it (for example an earlier enrollment that stopped before writing "
        "its binding). Astrid never adopts or deletes it: remove it by hand and enroll again, or "
        "adopt it by hand. Nothing was changed."),
    # Formatted with the two paths of the home this enrollment just created.
    "custody_enrollment_incomplete": (
        "Enrollment created the custody home at {home_root} and its witness at {witness_root}, "
        "but could not write the binding that names them, so apply cannot use them. Astrid never "
        "adopts or deletes a home on its own: remove both directories by hand and run `"
        + ENROLL_COMMAND + "` again, or adopt them by hand. Nothing else was changed."),
    **{code: ("The enrolled custody home failed its integrity checks (missing, not owner-only, or "
              "its witness does not match). Astrid never repairs, replaces or re-creates it on its "
              "own; inspect it yourself. Nothing was written.")
       for code in ("untrusted_home", "lost_custody_not_new_home", "currentness_unproved")},
    "runtime_session_unavailable": (
        "Astrid could not open a verified Runtime session, which apply and enrollment need to know "
        "your realm and actor. Start Astrid and try again. Nothing was written."),
}


def state_home(environ: Mapping[str, str] | None = None) -> Path:
    """The Agent state home, resolved the same way as ``astrid.env``."""
    env = os.environ if environ is None else environ
    value = env.get(ASTRID_HOME, "").strip()
    return (Path(value).expanduser() if value else Path.home() / ".astrid").resolve()


def custody_root(environ: Mapping[str, str] | None = None) -> Path:
    return state_home(environ) / CUSTODY_DIRECTORY


def binding_path(environ: Mapping[str, str] | None = None) -> Path:
    return custody_root(environ) / BINDING_NAME


def _roots(root: Path, epoch: int) -> tuple[Path, Path]:
    return root / f"home-{epoch}", root / f"witness-{epoch}"


def _validate_binding(value: Any) -> dict:
    """Closed binding shape; a mismatch is never repaired or defaulted."""
    try:
        if type(value) is not dict or set(value) != set(BINDING_FIELDS) or value["schema"] != BINDING_SCHEMA:
            raise RecordRefused("custody_binding_invalid")
        for name in ("home_root", "witness_root"):
            if not isinstance(value[name], str) or not Path(value[name]).is_absolute():
                raise RecordRefused("custody_binding_invalid")
        check_hex32(value["home_id"])
        if type(value["home_epoch"]) is not int or value["home_epoch"] < 1:
            raise RecordRefused("custody_binding_invalid")
        check_identifier(value["realm_id"])
        check_identifier(value["actor_id"])
        issuer = value["issuer"]
        if type(issuer) is not dict or set(issuer) != set(_ISSUER_FIELDS):
            raise RecordRefused("custody_binding_invalid")
        for name in _ISSUER_FIELDS:
            check_identifier(issuer[name])
    except RecordRefused:
        raise ApplyRefused("custody_binding_invalid") from None
    return value


def load_binding(environ: Mapping[str, str] | None = None) -> dict | None:
    """Read the binding through Runtime's owner-only check, or ``None``.

    Absence is the only ``None``. A symlinked, non-owner-only, oversized or
    malformed binding refuses; it is never treated as "not enrolled".
    """
    root = custody_root(environ)
    path = root / BINDING_NAME
    if not os.path.lexists(root) and not os.path.lexists(path):
        return None
    try:
        _check_entry(root, directory=True, code=_UNTRUSTED)
        if not os.path.lexists(path):
            return None
        raw = _read(path, limit=_SMALL, missing="custody_unavailable")
    except RecordRefused as exc:
        if exc.code == "custody_unavailable":
            return None
        raise ApplyRefused(_UNTRUSTED if exc.code in ("untrusted_home", _UNTRUSTED)
                           else "custody_binding_invalid") from None
    try:
        value = strict_loads(raw, limit=_SMALL)
    except RecordRefused:
        raise ApplyRefused("custody_binding_invalid") from None
    if canonical(value) != raw:
        raise ApplyRefused("custody_binding_invalid")
    return _validate_binding(value)


def open_home(context: AuthenticatedContext, *, issuer: IssuerIdentity | None = None,
              environ: Mapping[str, str] | None = None) -> OperationHome:
    """Open the enrolled home for the live verified context, or refuse.

    Order: enrollment exists, recorded realm/actor equal the live handshake,
    recorded issuer equals the current issuer, then RS1.5's own ``open``
    checks (owner-only roots, HMAC over home and witness, issuer equality).
    """
    binding = load_binding(environ)
    if binding is None:
        raise ApplyRefused("custody_unavailable")
    if (binding["realm_id"], binding["actor_id"]) != (context.realm_id, context.actor_id):
        raise ApplyRefused("custody_context_mismatch")
    issuer = current_issuer() if issuer is None else issuer
    if binding["issuer"] != issuer.as_dict():
        raise ApplyRefused("untrusted_issuer")
    try:
        return OperationHome.open(binding["home_root"], binding["witness_root"], home_id=binding["home_id"],
                                  home_epoch=binding["home_epoch"], context=context, issuer=issuer)
    except RecordRefused as exc:
        raise ApplyRefused(exc.code) from None


def _private_root(root: Path) -> None:
    """Create the owner-only custody directory, or check the existing one."""
    if os.path.lexists(root):
        try:
            _check_entry(root, directory=True, code=_UNTRUSTED)
        except RecordRefused:
            raise ApplyRefused(_UNTRUSTED) from None
        return
    root.parent.mkdir(parents=True, exist_ok=True)
    try:
        _mkdir_private(root)
    except OSError:
        raise ApplyRefused("untrusted_home") from None


def enroll(context: AuthenticatedContext, *, issuer: IssuerIdentity | None = None,
           environ: Mapping[str, str] | None = None, reenroll: bool = False) -> dict:
    """Create the custody home and its binding; never adopt or replace one.

    First enrollment refuses if a binding, home or witness already exists.
    ``reenroll`` is only for an upgrade: the binding must exist, belong to
    the same realm and actor, and name a different issuer. It creates a fresh
    home at the next epoch and switches the binding; the old home and its
    operations stay where they are, untouched and not carried forward. If the
    binding cannot be written after the home was created, this refuses
    ``custody_enrollment_incomplete`` naming that unbound home, which is left
    in place for the owner to remove or adopt by hand.
    """
    issuer = current_issuer() if issuer is None else issuer
    root = custody_root(environ)
    path = root / BINDING_NAME
    previous = load_binding(environ)
    if previous is None:
        if reenroll:
            raise ApplyRefused("custody_unavailable")
        epoch = 1
    else:
        if not reenroll:
            raise ApplyRefused("custody_already_enrolled")
        if (previous["realm_id"], previous["actor_id"]) != (context.realm_id, context.actor_id):
            raise ApplyRefused("custody_context_mismatch")
        if previous["issuer"] == issuer.as_dict():
            raise ApplyRefused("reenroll_not_needed")
        epoch = previous["home_epoch"] + 1
    _private_root(root)
    home_root, witness_root = _roots(root, epoch)
    try:
        home_id = OperationHome.enroll(home_root, witness_root, issuer=issuer, home_epoch=epoch)
    except RecordRefused as exc:
        raise ApplyRefused(exc.code) from None
    binding = {"schema": BINDING_SCHEMA, "home_root": str(home_root), "witness_root": str(witness_root),
               "home_id": home_id, "home_epoch": epoch, "realm_id": context.realm_id,
               "actor_id": context.actor_id, "issuer": issuer.as_dict()}
    payload = canonical(_validate_binding(binding))
    try:
        if previous is None:
            _write_new(path, payload)
            from runtime_protocol import platform as native
            native.fsync_directory(os.fspath(root))
        else:
            _atomic_write(path, payload)
    except OSError:
        # The home now exists without a binding. Name it; never remove it.
        refusal = ApplyRefused("custody_enrollment_incomplete")
        refusal.paths = {"home_root": str(home_root), "witness_root": str(witness_root)}
        raise refusal from None
    return binding


def live_context() -> AuthenticatedContext:
    """Realm, actor and session from a verified Runtime handshake.

    ``AstridClient.open`` validates the handshake (session id present, realm
    and actor equal to the launcher's, the exact scopes) before returning.
    """
    from astrid.sdk.client import AstridClient

    try:
        with AstridClient.open_from_launcher(start_pack_host=False) as client:
            identity = client.session_identity()
        return AuthenticatedContext(identity["realm_id"], identity["actor_id"], identity["session_id"])
    except Exception:  # noqa: BLE001 - any failure is the same fixed refusal, no detail
        raise ApplyRefused("runtime_session_unavailable") from None


def enrollment_envelope(binding: dict | None, *, refused: str | None = None,
                        previous_epoch: int | None = None, platform: str | None = None,
                        paths: dict | None = None) -> dict:
    """The command's JSON output: what was created, or the named refusal."""
    label = boundary_status(platform)
    if refused is not None:
        step = REFUSAL_STEPS.get(refused, "Nothing was changed.")
        if paths:
            step = step.format(**paths)
        return {"schema": ENROLLMENT_SCHEMA, "status": "refused", "reason": refused,
                "binding": None, "next_step": step, "platform": label, "notice": label["notice"],
                **({"unbound_home": dict(paths)} if paths else {})}
    statement = (f"Enrolled a custody home for requirements --apply at {binding['home_root']}, with its "
                 f"witness at {binding['witness_root']}, for realm {binding['realm_id']} and actor "
                 f"{binding['actor_id']}. Apply uses it from now on. These are owner-only files of "
                 "this OS user: they keep other users out, but not other programs running as you.")
    if previous_epoch is not None:
        statement += (f" The previous custody home (epoch {previous_epoch}) was left untouched; its "
                      "operations are not carried forward.")
    return {"schema": ENROLLMENT_SCHEMA, "status": "enrolled", "reason": None,
            "binding": dict(binding), "next_step": statement,
            "platform": label, "notice": label["notice"]}


def main(args, *, output=None, errors=None, context: Callable[[], AuthenticatedContext] | None = None,
         environ: Mapping[str, str] | None = None, platform: str | None = None) -> int:
    """Handler for ``astrid generate requirements-enroll [--reenroll]``."""
    output = sys.stdout if output is None else output
    errors = sys.stderr if errors is None else errors
    label = boundary_status(platform)
    if label["notice"]:
        print(label["notice"], file=errors, flush=True)
    reenroll = bool(getattr(args, "reenroll", False))
    try:
        previous = load_binding(environ)
        # Refuse a plain second enrollment before opening the Runtime.
        if previous is not None and not reenroll:
            raise ApplyRefused("custody_already_enrolled")
        if previous is None and reenroll:
            raise ApplyRefused("custody_unavailable")
        live = (context or live_context)()
        binding = enroll(live, environ=environ, reenroll=reenroll)
        envelope = enrollment_envelope(binding, previous_epoch=previous["home_epoch"] if previous else None,
                                       platform=platform)
    except ApplyRefused as exc:
        envelope = enrollment_envelope(None, refused=exc.code, platform=platform,
                                       paths=getattr(exc, "paths", None))
    print(json.dumps(envelope, indent=2, sort_keys=True), file=output)
    if envelope["status"] == "enrolled":
        print(envelope["next_step"], file=errors)
        return 0
    return 2


__all__ = ["BINDING_SCHEMA", "ENROLL_COMMAND", "REENROLL_COMMAND", "REFUSAL_STEPS", "binding_path",
           "custody_root", "enroll", "enrollment_envelope", "live_context", "load_binding", "main",
           "open_home", "state_home"]

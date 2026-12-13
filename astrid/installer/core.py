"""Install transactions. Runtime owns workspace identity, migration and backups."""

from __future__ import annotations

import json
import os
import re
import stat
import uuid
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .boot_restore import restore_pre_restamp_boot_manifest
from .launcher import install as install_launcher
from .launcher import install_runtime
from .progress import phase
from .support import HELP_MESSAGE


class VerificationError(RuntimeError):
    """The installed Runtime's browser door did not pass its readiness check."""

    def __init__(self, message: str, *, safe_message: str | None = None) -> None:
        super().__init__(message)
        self.safe_message = safe_message


class RuntimeOperationError(RuntimeError):
    """A Runtime command failed, retaining its machine-readable report."""

    def __init__(self, message: str, *, details=None) -> None:
        super().__init__(message)
        self.details = details


def is_lifecycle_refusal(exc: BaseException) -> bool:
    """Recognize Runtime's explicit pre-destruction lifecycle report."""
    return (isinstance(exc, RuntimeOperationError)
            and isinstance(exc.details, dict) and exc.details.get("safe") is False)


class BackupSpaceError(RuntimeError):
    """The update cannot fit its workspace backup on the program disk."""


def linked(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        # Path.is_junction is unavailable on the pinned Python 3.11. This
        # also rejects other Windows reparse points before recursive copies.
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT"))
    except FileNotFoundError:
        return False


def absolute(value: str | Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"An absolute path is required: {path}")
    path = Path(os.path.abspath(path))
    for entry in (path, *path.parents):
        if linked(entry):
            raise ValueError(f"Managed paths cannot contain links: {entry}")
    return path


def read_json(path: Path) -> dict:
    if not path.exists():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected an object in {path}")
    return value


def windows_private(target) -> None:
    """Give an installer record or directory a protected owner/SYSTEM DACL on Windows.

    Runtime admits stopped-Pinokio evidence only through ``read_private``,
    which needs a protected DACL on the file and on its parent; an inherited
    DACL never qualifies. POSIX permissions are unchanged.
    """
    from runtime_protocol import platform

    if platform.sys.platform == "win32":
        platform.owner_only(target)


def write_json(path: Path, value: dict) -> None:
    from runtime_protocol import platform
    from runtime_protocol.platform import durable_replace

    if platform.sys.platform == "win32" and not path.parent.exists():
        platform.private_directory(path.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    windows_private(temporary)  # The rename keeps the protected descriptor.
    durable_replace(temporary, path)


TERMINAL_STEPS = frozenset({"complete", "rolled_back"})
# How long a just-started Runtime may take to become ready: the installer, the
# app updater and `astrid-runtime up/restart` all wait this long.
RUNTIME_READY_TIMEOUT = 180
# Timeline history guard layer 1 first ships with release-15 Runtimes.
HISTORY_GUARD_RELEASE = 15


def pending_transaction(root: Path) -> dict | None:
    """Return the update journal under root only while its step is not terminal."""
    journal = read_json(root / "update-transaction.json")
    if not journal or journal.get("step") in TERMINAL_STEPS:
        return None
    return journal


def owned_by_local_update(journal: dict) -> bool:
    context = journal.get("transaction_context")
    return isinstance(context, dict) and context.get("owner") == "local-update"


def separate_roots(root: Path, data: Path) -> bool:
    """Return whether program files and the workspace are disjoint directories."""
    return not (data == root or data in root.parents or root in data.parents)


def version_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value):
        raise ValueError("Invalid installation version identifier.")
    return value


@dataclass(frozen=True)
class Version:
    root: Path
    python: Path
    profile: Path
    env: dict[str, str]
    release: int = 0
    managed_by: str | None = None

    def __post_init__(self) -> None:
        if type(self.release) is not int or self.release < 0:
            raise ValueError("The install manifest release must be a nonnegative integer.")
        if self.managed_by not in {None, "pinokio"}:
            raise ValueError("Invalid installation manager.")
        env = dict(self.env)
        object.__setattr__(self, "env", env)
        env["ASTRID_INSTALL_RELEASE"] = str(self.release)
        env["ASTRID_INSTALL_MANAGED_BY"] = self.managed_by or ""

    def document(self) -> dict:
        return {"root": str(self.root), "python": str(self.python),
                "profile": str(self.profile), "env": dict(self.env),
                "identity": {"release": self.release, "managed_by": self.managed_by}}

    @classmethod
    def load(cls, value: dict) -> "Version":
        python = Path(value["python"])
        absolute(python.parent)  # POSIX venv interpreters themselves are links.
        root = absolute(value["root"])
        # Legacy reconstruction is read-only. Persist only after recovery and
        # successful stop admission (or a healthy repair requiring no stop).
        identity = value["identity"] if "identity" in value else install_identity(root)
        if not isinstance(identity, dict):
            raise ValueError("Invalid installation identity in version record.")
        release, managed_by = identity.get("release"), identity.get("managed_by")
        if type(release) is not int or release < 0 or managed_by not in {None, "pinokio"}:
            raise ValueError("Invalid installation identity in version record.")
        return cls(root, python, absolute(value["profile"]), value["env"], release, managed_by)


def install_release(manifest: dict) -> int:
    """Return the validated decimal release from a staged version manifest."""
    release = manifest.get("release", 0)
    if type(release) is not int or release < 0:
        raise ValueError("The install manifest release must be a nonnegative integer.")
    return release


def install_identity(version_root: Path) -> dict:
    """Derive a managed install's identity from its immutable manifest and marker."""
    managed_by = read_json(version_root.parent.parent / "install.json").get("managed_by")
    if managed_by not in {None, "pinokio"}:
        raise ValueError("Invalid installation manager in install record.")
    return {"release": install_release(read_json(version_root / "manifest.json")),
            "managed_by": managed_by}


def persist_install_identity(version: Version, program_root: Path, *,
                             selection: Path | None = None, fields: dict | None = None) -> None:
    """Stamp version metadata and merge the K2 identity at a caller's commit point."""
    record = read_json(selection) if selection is not None else {}
    if record and record.get("owner") != "haus.astrid.runtime":
        raise ValueError("The service record belongs to another installer.")
    if version.root.parent == program_root / "versions":
        path = version.root / "version.json"
        if read_json(path) != version.document():
            write_json(path, version.document())
    if selection is not None and (record or fields):
        updated = {**record, **(fields or {}), "identity": version.document()["identity"]}
        updated.pop("uninstalled", None)
        if updated != record:
            write_json(selection, updated)


def inspect_schema(backend, version: Version, realm: dict, *, require_current: bool = True) -> dict:
    """Read the selected Runtime's canonical workspace schema without mutation."""
    script = (
        "import json,sys; from pathlib import Path; "
        "from runtime_protocol.upgrade import inspect_canonical_schema; from runtime_protocol.store import SCHEMA_VERSION; "
        "value=inspect_canonical_schema(Path(sys.argv[1]), expected_realm_id=sys.argv[2]); "
        "print(json.dumps({'identity':value,'target':SCHEMA_VERSION}))"
    )
    value = json.loads(backend.run(
        [version.python, "-X", "utf8", "-I", "-c", script, realm["realm_root"], realm["realm_id"]],
        extra_env=version.env, timeout=120,
    ))
    if require_current and value["identity"]["version"] != value["target"]:
        raise ValueError("This release needs a workspace migration. Choose Pinokio's Update button.")
    return value


def schema_unchanged(backend, old: Version, candidate: Version, realm: dict) -> bool:
    """Whether ``candidate`` serves the current workspace without Runtime ``upgrade``.

    Direct and Pinokio updates skip the backup and ``upgrade`` when this holds.
    """
    old_schema = inspect_schema(backend, old, realm, require_current=False)
    candidate_schema = inspect_schema(backend, candidate, realm, require_current=False)
    return (old_schema == candidate_schema
            and candidate_schema["identity"]["version"] == candidate_schema["target"])


def update_required(mode: str, manifest: dict, old: Version, *, managed_by: str | None = None) -> bool:
    """C2b numeric dispatch, shared by service and foreground adapters."""
    release = install_release(manifest)
    if release < old.release and mode != "update":
        if managed_by == "pinokio":
            raise ValueError(
                "This Astrid is newer than astrid.haus offers. Choose Pinokio's Update button when a newer release is available."
            )
        raise ValueError(
            "This Astrid is newer than astrid.haus offers. Try again when astrid.haus has a newer release."
        )
    return mode == "update" or release > old.release


def release_name(release: int) -> str:
    """How the installer's phase lines name a release; a release-less manifest is just Astrid."""
    return f"Release {release}" if release else "Astrid"


def version_name(version) -> str:
    return release_name(getattr(version, "release", 0))


def current(root: Path) -> Version | None:
    pointer = root / "current"
    if not pointer.exists():
        return None
    name = version_id(pointer.read_text(encoding="utf-8").strip())
    record = absolute(root / "versions" / name / "version.json")
    # Removal can delete version metadata before a locked pointer is released.
    # The service's retained selection can still finish uninstalling this root.
    if not record.exists() and not linked(record):
        return None
    version = Version.load(read_json(record))
    if version.root != root / "versions" / name:
        raise ValueError("The current version points outside the managed directory.")
    return version


def switch(root: Path, version: Version) -> None:
    from runtime_protocol.platform import durable_replace

    name = version_id(version.root.name)
    if version.root != root / "versions" / name:
        raise ValueError("The current pointer must name a managed version.")
    pointer = root / "current.tmp"
    with pointer.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(name + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    windows_private(pointer)
    durable_replace(pointer, root / "current")


@contextmanager
def update_context(backend, transaction: dict, *, recovering: bool = False):
    """Keep transaction context and any admitted manager alive through C2."""
    previous = getattr(backend, "_update_transaction", None)
    retained = getattr(backend, "_update_authority", None)
    backend._update_transaction = (transaction, recovering)
    with ExitStack() as lifetime:
        backend._update_authority = retained if retained is not None else lifetime
        try:
            yield
        finally:
            backend._update_transaction = previous
            backend._update_authority = retained


def _check_update_manager(backend):
    check = getattr(backend, "check_update_manager", None)
    if callable(check):
        check()


def rollback_transaction(root: Path, data: Path, backend, transaction: dict, *,
                        stop, switch_old, activate_old, save,
                        restore_workspace: bool = True, say=print) -> None:
    """Apply the shared stop, optional restore, selection and ready rollback."""
    old = Version.load(transaction["old"])
    candidate = Version.load(transaction["candidate"]) if transaction.get("candidate") else None
    realm = transaction["realm"]
    backup = transaction.get("backup")
    kind = transaction.get("transaction_kind", "migration")
    with update_context(backend, transaction, recovering=True):
        # Before migration the old version owns manager cleanup. A later
        # migration can run the candidate before publishing its pointer.
        if kind == "app" or transaction.get("step") in {"recovering", "rollback_selected"}:
            stop_version = current(root) or old
        elif transaction.get("step") in {"stopping", "stopped"}:
            stop_version = old
        else:
            stop_version = candidate or old
        stop(stop_version, data)
        _check_update_manager(backend)
        save("recovering")
        if backup is not None and restore_workspace and kind == "migration":
            _check_update_manager(backend)
            backend.restore(old, data, realm, backup)
        # A same-schema candidate can have installed the history guard layer
        # even when no workspace backup was taken. Replay after restore as well:
        # the candidate's offline command is idempotent on a stopped realm.
        remove_guards = getattr(backend, "remove_history_guards", None)
        warning = None
        remedy = ('With the realm stopped, run the following command using a working release-15 '
                  'Runtime: astrid-runtime-protocol remove-history-guards --root "<realm root>" '
                  '--confirm "REMOVE HISTORY GUARDS <realm id>", or re-run the update.')
        # An older candidate cannot have installed the layer, and re-selecting
        # the very version that is already old needs no guard removal.
        if (candidate is not None and remove_guards is not None
                and candidate.release >= HISTORY_GUARD_RELEASE and candidate != old):
            warning = remove_guards(candidate, realm["realm_root"], realm["realm_id"])
            if warning is not None:
                # Persist before selection so an interrupted recovery retains
                # the uncertainty even if the old Runtime cannot open.
                save("recovering", history_guard_removal=f"unverified: {warning}")
                say(f"Warning: history guard removal is unverified ({warning}). "
                    f"A guarded realm may be refused by the older Runtime. {remedy}")
            elif "history_guard_removal" in transaction:
                save("recovering", history_guard_removal="verified or not applicable")
        if candidate is not None and old.release < 13 <= candidate.release:
            # R13 retires the R9--R12 boot rows even without a Runtime schema
            # change (and therefore without an installer workspace backup).
            # The host support root is the runtime directory under the data root.
            restore_pre_restamp_boot_manifest(
                Path(data) / "runtime", remove_if_missing=not (backup is not None and restore_workspace and kind == "migration"),
            )
        _check_update_manager(backend)
        _check_update_manager(backend)
        rollback_defaults = getattr(backend, "rollback_default_packs", None)
        if rollback_defaults is not None:
            rollback_defaults(old, candidate)
        switch_old(old, candidate)
        save("rollback_selected")
        try:
            _check_update_manager(backend)
            activate_old(old, data, realm)
            _check_update_manager(backend)
        except Exception as exc:   # noqa: BLE001 - add the recovery remedy without losing the cause
            if warning is None or is_lifecycle_refusal(exc):
                raise
            raise RuntimeError(f"Previous Runtime activation failed ({exc}). {remedy}") from exc
        save("rolled_back")


def recover_transaction(root: Path, data: Path, backend, *, stop, switch_old,
                       activate_old, restore_workspace: bool = True,
                       say=print, save=None) -> None:
    """Replay one interrupted update using its retained old version.

    A durable ``staged`` record is still pre-stop: recovery closes it without
    touching the currently running owner. ``stopping`` is the stop intent and
    must be fenced again because the process may have died between stop and
    publishing ``stopped``.
    """
    transaction = read_json(absolute(root / "update-transaction.json"))
    if not transaction or transaction.get("step") in TERMINAL_STEPS:
        return
    if (transaction.get("format") != "astrid-install-update/v1"
            or not isinstance(transaction.get("operation_id"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", transaction.get("operation_id", ""))
            or absolute(transaction["data_root"]) != absolute(data)):
        raise ValueError("The interrupted update identity does not match this installation.")
    if transaction.get("step") == "deferred":
        raise ValueError("The deferred update must continue through its normal launch entry, not rollback.")
    if transaction.get("transaction_kind") not in {None, "migration", "app"}:
        raise ValueError("The interrupted update transaction kind is invalid.")
    persist_callback = save
    if persist_callback is None:
        installer = Installer(root, data, backend)

        def persist_default(step, **details):
            return installer._save_update(transaction, step, **details)
        persist_callback = persist_default

    def write_step(step, **details):
        if type(transaction.get("legacy_systemd_enabled")) is bool:
            details.setdefault("legacy_systemd_enabled", transaction["legacy_systemd_enabled"])
        transaction.update(step=step, **details)
        persisted = persist_callback(step, **details)
        if isinstance(persisted, dict):
            # The existing writer adds its activation-lock binding. Carry its
            # actual output into the retained C2 context, not a fresh disk read
            # that could silently adopt a concurrently changed journal.
            transaction.update(persisted)

    # New journals publish staged before any stop or workspace backup. The old
    # v1 migration writer published staged only after stop and backup, so it
    # still needs the rollback path below.
    if (transaction.get("step") == "staged"
            and transaction.get("transaction_kind") in {"migration", "app"}
            and transaction.get("backup") is None):
        if transaction.get("deferred_update"):
            from .deferred import close_staged

            close_staged(backend, transaction, lambda: write_step("complete", outcome="recovered_before_stop"))
            return
        write_step("complete", outcome="recovered_before_stop")
        return
    realm = transaction["realm"]
    absolute(realm["realm_root"])
    backup = transaction.get("backup")
    if backup and "root" in backup:
        retained = absolute(backup["root"])
        if retained.parent != absolute(root / "backups"):
            raise ValueError("The interrupted update backup is outside this installation.")
    publish = getattr(backend, "publish_launch_admission", None)
    selected = current(root) or Version.load(transaction["old"])
    legacy_check = getattr(backend, "_legacy_linux_update", None)
    defer_publication = bool(transaction.get("deferred_update")) or callable(legacy_check) and (
        legacy_check(selected) or legacy_check(Version.load(transaction["old"]))
        and transaction.get("transaction_kind") in {None, "migration"})

    def publish_recovery_launcher():
        install_runtime(root)
        if publish is not None:
            publish(selected, data)

    recovery_stop = stop
    if defer_publication:
        # An uncertain R15 stop is re-admitted from live supervisor/quiescence
        # before changing launchers, the loaded action or the recovery journal.
        # No old CLI and no second label-based systemd stop are involved.
        def recovery_stop(version, workspace):
            stop(version, workspace)
            publish_recovery_launcher()
    else:
        publish_recovery_launcher()
    say("Recovering the interrupted Astrid update.")
    rollback_transaction(
        root, data, backend, transaction, stop=recovery_stop, switch_old=switch_old,
        activate_old=activate_old, restore_workspace=restore_workspace,
        save=write_step, say=say,
    )
    install_launcher(root)


class Installer:
    def __init__(self, root: Path, data: Path, backend, *, say=print, managed_by: str | None = None):
        self.root, self.data, self.backend, self.say = root, data, backend, say
        self.managed_by = managed_by
        self.outcomes = {"startup": "not confirmed", "command": None, "skills": None}

    def _activate(self, version: Version, realm_id: str) -> None:
        self.backend.register(version, self.data)
        if self.managed_by != "pinokio":
            self._observe_autostart()
            with self._phase(f"Starting {version_name(version)}"):
                self.backend.start(version, self.data)
            with self._phase(f"Checking {version_name(version)} started"):
                self.backend.verify(version, self.data, realm_id, timeout=RUNTIME_READY_TIMEOUT)
        elif self.backend.workspace(version, self.data)["realm_id"] != realm_id:
            raise VerificationError("The installed workspace identity changed.")

    def _phase(self, text: str):
        """One slow step a person cares about: a line, alive while it runs on a terminal."""
        return phase(self.say, text)

    def _stop(self, version: Version | None, data: Path):
        if version is None:
            return self.backend.stop(version, data)
        with self._phase(f"Stopping {version_name(version)}"):
            return self.backend.stop(version, data)

    def _observe_autostart(self) -> None:
        # Registration is distinct from the Runtime's readiness. Observation
        # must not turn a successful installation into a failure.
        self.outcomes["autostart_registered"] = None
        try:
            self.outcomes["autostart_registered"] = self.backend.service.login_service_exists()
        except Exception:  # noqa: BLE001 - observation is best effort
            pass

    def _publish_stop_admission(self, version: Version | None) -> None:
        publish = getattr(self.backend, "publish_launch_admission", None)
        if publish is not None and version is not None:
            install_runtime(self.root)
            publish(version, self.data)

    def _ready(self) -> None:
        if self.managed_by == "pinokio":
            self.outcomes["startup"] = "Pinokio owns startup"
            self.say("Astrid is installed. Choose Pinokio's Start button.")
        else:
            self.say("Open https://astrid.haus")
            self._open_command()

    def _open_command(self) -> None:
        try:
            self.backend.open()
        finally:
            self.outcomes["command"] = getattr(self.backend, "command_result", None)

    def _sync_skills_for_repair(self, version: Version) -> None:
        service = getattr(self.backend, "service", None)
        choices = getattr(service, "choices", None) or {}
        changed = bool(getattr(service, "skill_policy_changed", False))
        if choices.get("skills", True) and not choices.get("skill_copies", False) and not changed:
            return
        try:
            self.outcomes["skills"] = self.backend.sync_skills(version)
        except Exception:  # noqa: BLE001 - skill setup remains best effort
            self.say("Couldn't add Astrid's skill to your agents; see the log.")

    def _save_update(self, transaction: dict, step: str, **details) -> dict:
        if step in {"switched", "rollback_selected"}:
            import sys

            from .service import installer_lock_path

            # The entry points hold these locks over activation and recovery.
            # Rebind on recovery, which may run under a different installer home.
            service = getattr(self.backend, "service", None)
            held = getattr(service, "activation_lock_path", None)
            path = (self.root / ".app-update.lock" if self.managed_by == "pinokio"
                    else held or installer_lock_path(Path.home(), sys.platform))
            context = transaction.setdefault("transaction_context", {})
            if not isinstance(context, dict):
                raise ValueError("Invalid stopped-update activation context.")
            context["activation_lock_path"] = str(absolute(path))
        custody = getattr(self.backend, "_pinokio_custody", None)
        if custody is not None:
            custody.check()
            context = transaction.setdefault("transaction_context", {})
            if not isinstance(context, dict):
                raise ValueError("Invalid stopped-update activation context.")
            context["pinokio_lifetime_custody"] = True
        transaction.update(step=step, **details)
        write_json(absolute(self.root / "update-transaction.json"), transaction)
        binding = transaction.get("update_job")
        if step == "staged" and isinstance(binding, dict):
            marker_path = absolute(self.root / "install.json")
            marker = read_json(marker_path)
            job = marker.get("update_job")
            if (not isinstance(job, dict) or job.get("operation_id") != binding.get("operation_id")
                    or job.get("state") != "active"):
                raise ValueError("The accepted update job no longer matches the C2 transaction.")
            job["transaction_id"] = transaction["operation_id"]
            marker["update_job"] = job
            write_json(marker_path, marker)
        return transaction

    def _recover_update(self) -> None:
        """Replay rollback before inspecting mutable support or choosing an operation."""
        if self.managed_by != "pinokio":
            from .r0_stop import refuse_legacy_r0_recovery, refuse_unintegrated_r1_handoff

            service = getattr(self.backend, "service", None)
            if service is not None:
                refuse_unintegrated_r1_handoff(self.root, service)
            refuse_legacy_r0_recovery(self.root)
        pending = read_json(absolute(self.root / "update-transaction.json"))
        if pending and pending.get("step") not in TERMINAL_STEPS and owned_by_local_update(pending):
            raise ValueError("Use Astrid's local launcher to recover the interrupted app update.")
        if pending and pending.get("step") not in TERMINAL_STEPS \
                and pending.get("transaction_kind") == "app":
            raise ValueError("Choose Pinokio's Update button to recover the interrupted update.")

        def switch_old(old: Version, _candidate: Version | None) -> None:
            if current(self.root) in (None, old):
                return  # the pointer never moved; nothing to re-publish
            if old.root.parent == self.root / "versions":
                switch(self.root, old)
            else:
                (self.root / "current").unlink(missing_ok=True)

        recover_transaction(
            self.root, self.data, self.backend,
            stop=self.backend.stop, switch_old=switch_old,
            activate_old=lambda old, _data, realm: self._activate(old, realm["realm_id"]),
            say=self.say,
            save=lambda step, **details: self._save_update(pending, step, **details),
        )

    def _run_update_transaction(self, old: Version, realm: dict, *, prepare, stop,
                                 switch_candidate, switch_old, activate, activate_old,
                                 backup=None, migrate=None, restore_workspace: bool = True,
                                 kind: str = "migration",
                                 transaction_context: dict | None = None, resume=None) -> Version:
        """Run the one durable stop/switch/ready/rollback policy for updates.

        ``prepare`` stages and validates while the old owner is still running.
        The caller owns app-specific lock handoffs inside the switch callbacks;
        all other transaction ordering and recovery state stays here.
        """
        if old.release == 0 and self.managed_by != "pinokio":
            from .r0_stop import R0StopError

            raise R0StopError("R0 cannot enter the legacy in-place update transaction; use the copy-only upgrade boundary.")
        with ExitStack() as authority:
            legacy_context = getattr(self.backend, "legacy_update_stop", None)
            legacy_stop = (authority.enter_context(legacy_context(old, self.data, realm=realm))
                           if callable(legacy_context) else None)
            candidate = prepare()
            transaction = {
                "format": "astrid-install-update/v1", "operation_id": uuid.uuid4().hex,
                "transaction_kind": kind, "data_root": str(self.data),
                "old": old.document(), "realm": realm, "backup": None,
                "candidate": candidate.document(),
            }
            if resume is not None:
                import copy

                if (legacy_stop is None or legacy_stop.owner is not None or candidate != resume.candidate
                        or old != resume.old or realm != resume.transaction["realm"]):
                    raise ValueError("The deferred continuation no longer matches its quiescent transaction.")
                resume.validate(legacy_stop.inspection)
                legacy_stop.on_validate = resume.validate
                transaction = copy.deepcopy(resume.transaction)
            if legacy_stop is not None and legacy_stop.systemd_enabled is not None:
                # Configuration preference only; never serialized stop authority.
                transaction["legacy_systemd_enabled"] = legacy_stop.systemd_enabled
            log = getattr(self.backend, "log", None)
            if isinstance(log, (str, Path)):
                transaction["log_path"] = str(absolute(Path(log)))
            update_job_operation_id = getattr(self.backend, "_update_job_operation_id", None)
            if update_job_operation_id:
                transaction["update_job"] = {"operation_id": update_job_operation_id}
            if transaction_context is not None:
                # Adapter-owned recovery context lives in the shared journal,
                # and is durable before any owner stop or checkout movement.
                transaction["transaction_context"] = transaction_context
            authority.enter_context(update_context(self.backend, transaction))
            publish = getattr(self.backend, "publish_launch_admission", None)
            journal_started = False

            def publish_stop_intent():
                nonlocal journal_started
                self._save_update(transaction, "staged")
                journal_started = True
                if legacy_stop is None:
                    install_runtime(self.root)
                    if publish is not None:
                        publish(old, self.data)
                # R15 supervisor admission invokes this only inside Runtime's
                # final fence, before its stopping marker/first manager action.
                self._save_update(transaction, "stopping")

            if legacy_stop is None:
                publish_stop_intent()
            else:
                legacy_stop.on_admitted = publish_stop_intent

            def rollback_after(failure):
                try:
                    rollback_transaction(
                        self.root, self.data, self.backend, transaction,
                        stop=stop, switch_old=switch_old, activate_old=activate_old,
                        restore_workspace=restore_workspace, say=self.say,
                        save=lambda step, **details: self._save_update(
                            transaction, step, **details),
                    )
                except (Exception, KeyboardInterrupt) as recovery:
                    if is_lifecycle_refusal(recovery):
                        raise
                    combined = RuntimeError(
                        f"Update failed ({failure}); recovery also failed ({recovery}).")
                    combined.step = getattr(failure, "step", None) or "update"
                    raise combined from failure

            try:
                stop(old, self.data)
            except (Exception, KeyboardInterrupt) as failure:
                if legacy_stop is not None and not journal_started:
                    # No admission means no transaction/launcher/selection
                    # writes and no rollback action against the live owner.
                    raise
                if is_lifecycle_refusal(failure):
                    try:
                        self._save_update(transaction, "complete", outcome="stop_refused")
                    except (Exception, KeyboardInterrupt) as journal_failure:  # noqa: BLE001 - note the journal failure on the original refusal
                        failure.add_note(
                            f"Could not durably cancel the staged update after the stop refusal: {journal_failure!r}")
                elif legacy_stop is None or legacy_stop.consumed:
                    rollback_after(failure)
                # A supervisor request may have acted before a timeout. Keep
                # the existing stopping journal for re-admission on retry;
                # do not issue a second stop or activate over uncertain exit.
                raise
            finally:
                if legacy_stop is not None:
                    legacy_stop.on_admitted = None

            backup_image = None
            try:
                _check_update_manager(self.backend)
                if legacy_stop is not None:
                    install_runtime(self.root)
                    if publish is not None:
                        publish(old, self.data)
                self._save_update(transaction, "stopped")
                if backup is not None:
                    _check_update_manager(self.backend)
                    backup_image = backup(old, self.data, realm)
                    transaction["backup"] = backup_image
                    self._save_update(transaction, "backed_up", backup=backup_image)
                if migrate is not None:
                    _check_update_manager(self.backend)
                    migrate(candidate, self.data, realm)
                    self._save_update(transaction, "migrated")
                _check_update_manager(self.backend)
                _check_update_manager(self.backend)
                apply_defaults = getattr(self.backend, "apply_default_packs", None)
                if apply_defaults is not None:
                    apply_defaults(candidate, old)
                switch_candidate(candidate)
                self._save_update(transaction, "switched")
                _check_update_manager(self.backend)
                activate(candidate, self.data, realm)
                _check_update_manager(self.backend)
                install_launcher(self.root)
                self._save_update(transaction, "verified")
                self._last_update_backup = backup_image
                if kind == "migration":
                    self.backend.finish(old, candidate, backup_image)
                self._save_update(transaction, "complete")
                return candidate
            except (Exception, KeyboardInterrupt) as failure:
                rollback_after(failure)
                raise

    def run(self, mode: str, manifest: dict, *, delete_data: bool = False,
            bundle: Path | None = None) -> None:
        if self.managed_by != "pinokio":
            from .r0_stop import refuse_unintegrated_r1_handoff

            service = getattr(self.backend, "service", None)
            if service is not None:
                refuse_unintegrated_r1_handoff(self.root, service)
        if (self.managed_by == "pinokio" and mode in {"install", "update"}
                and current(self.root) is not None):
            from .app_update import update_pinokio

            return update_pinokio(self.root, self.backend, manifest, say=self.say,
                                  force=mode == "update")
        if self.managed_by != "pinokio" and mode in {"install", "update"}:
            from .r0_stop import R0StopError, is_r0_installation
            if is_r0_installation(self.root, getattr(self.backend, "service", None)):
                # Public CLI performs Piece A under the per-user installer
                # lock. Programmatic callers cannot bypass that boundary or
                # create the legacy journal/launcher on R0.
                raise R0StopError("R0 requires the copy-only upgrade boundary. Run the install line again.")
        # App updates use the same durable journal but have a separate entry
        # point. Serialize operations that recover or write that journal. Doctor
        # and uninstall do not run journal recovery; a first install has no
        # existing root or journal to serialize.
        if mode in {"doctor", "uninstall"} or not self.root.is_dir():
            return self._run_locked(mode, manifest, delete_data=delete_data, bundle=bundle)
        from .app_update import locked

        with locked(self.root / ".app-update.lock"):
            return self._run_locked(mode, manifest, delete_data=delete_data, bundle=bundle)

    def _run_locked(self, mode: str, manifest: dict, *, delete_data: bool = False,
                    bundle: Path | None = None, resume=None) -> None:
        pending = pending_transaction(self.root)
        if resume is None and mode in {"install", "update"} and pending and pending.get("step") == "deferred":
            from .deferred import resume_locked

            return resume_locked(self.backend, pending)
        if resume is None and mode not in {"doctor", "uninstall"}:
            self._recover_update()
        old = current(self.root)
        if old is not None and not old.python.is_file():
            old = None
        old = old or self.backend.existing(self.data)
        if (old is not None and old.release == 0 and self.managed_by != "pinokio"
                and mode in {"install", "update"}):
            from .r0_stop import R0StopError

            raise R0StopError("R0 requires the copy-only upgrade boundary. Run the install line again.")
        # The public install path is also the normal update check. Compare
        # only after journal recovery and after resolving the active owner;
        # explicit ``update`` remains the forced restage operation.
        if old is not None and mode not in {"doctor", "uninstall"}:
            if update_required(mode, manifest, old, managed_by=self.managed_by):
                mode = "update"
        if mode == "doctor":
            if old is None:
                raise ValueError("No installed Astrid version is available for doctor.")
            destination = self.backend.doctor(old, self.data, bundle)
            self.say(f"Astrid doctor bundle: {destination}")
            self.say(HELP_MESSAGE)
            return
        if mode == "uninstall":
            self.backend.preflight_remove(self.root, self.data, delete_data=delete_data)
            self._publish_stop_admission(old)
            self.backend.stop(old, self.data)
            if old is not None:
                try:
                    result = self.backend.remove_skills(old)
                except Exception as exc:  # noqa: BLE001 - retain sources for a cleanup retry
                    self.say("Couldn't clean up Astrid's skills; program files were kept. See the log.")
                    raise RuntimeError("Astrid skill cleanup failed; program files were kept.") from exc
                self.outcomes["skills"] = result
                for path in result.get("removed", []):
                    self.say(f"Astrid skill target removed: {path}")
                for conflict in result.get("conflicts", []):
                    self.say(f"Skill target preserved: {conflict.get('path', '(unknown path)')} "
                             f"({conflict.get('reason', 'ownership is ambiguous')}).")
                if not result.get("ok"):
                    self.say("Couldn't clean up Astrid's skills; program files were kept. See the log.")
                    raise RuntimeError("Astrid skill cleanup failed; program files were kept. See the log.")
            else:
                self.say("No selected interpreter is available for skill cleanup; skill targets were kept.")
            self.backend.unregister()
            residue = self.backend.remove(self.root, self.data, delete_data=delete_data)
            self.say("Astrid was uninstalled." if not residue else "Astrid was unregistered; some files remain.")
            for path in residue:
                self.say(f"Remaining: {path}")
            if not delete_data:
                self.say(f"Workspace kept at {self.data}.")
            return

        # Repair uses the selected code/tools and never migrates workspace data.
        # Missing release defaults use the same canonical group transaction,
        # only after the existing lifecycle stop fence.
        if old and mode != "update":
            realm = self.backend.workspace(old, self.data)
            check_defaults = getattr(self.backend, "default_packs_need_repair", None)
            repair_defaults = bool(check_defaults and check_defaults(old))
            repair_chat_command = getattr(self.backend, "repair_chat_command", None)
            chat_changed = bool(repair_chat_command and repair_chat_command(old))
            if self.managed_by == "pinokio":
                if repair_defaults:
                    raise ValueError("Choose Pinokio's Update button to repair the selected release defaults while stopped.")
                self.backend.register(old, self.data)
                self.outcomes["startup"] = "registered; Pinokio owns startup"
                install_launcher(self.root)
                try:
                    self.outcomes["skills"] = self.backend.sync_skills(old)
                except Exception:  # noqa: BLE001 - skill setup is best effort
                    self.say("Couldn't add Astrid's skill to your agents; see the log.")
                self._ready()
                return
            try:
                # The browser health endpoint refuses a changed Runtime identity
                # with runtime_identity_mismatch, which requires this restart.
                self.backend.verify(old, self.data, realm["realm_id"], timeout=3)
            except VerificationError:
                pass
            else:
                self.outcomes["startup"] = "running and ready"
                if not repair_defaults and not chat_changed and not self.backend.restart_required():
                    # The only repair path without registration still stamps
                    # legacy records, after recovery and healthy verification.
                    persist = getattr(self.backend, "persist_identity", None)
                    if persist is not None:
                        persist(old)
                    self._sync_skills_for_repair(old)
                    install_launcher(self.root)
                    self.say("Open https://astrid.haus")
                    self._open_command()
                    return
            self.say("Restarting Astrid with the installed version.")
            self._publish_stop_admission(old)
            self.backend.stop(old, self.data)
            if repair_defaults:
                self.backend.apply_default_packs(old, old)
            self.backend.register(old, self.data)
            self._observe_autostart()
            self.outcomes["startup"] = "configured; readiness not confirmed"
            install_launcher(self.root)
            self.backend.start(old, self.data)
            self.backend.verify(old, self.data, realm["realm_id"], timeout=RUNTIME_READY_TIMEOUT)
            self.outcomes["startup"] = "running and ready"
            self._sync_skills_for_repair(old)
            self.say("Open https://astrid.haus")
            self._open_command()
            return

        has_workspace = self.backend.has_workspace(self.data)
        reinstall = old is None and has_workspace and self.backend.reinstallable(self.data)
        realm = self.backend.workspace(old, self.data) if old else None
        if not old and has_workspace and not reinstall:
            raise ValueError("An existing workspace has no usable source profile; repair its profile before installing.")
        if old:
            if resume is None:
                legacy_check = getattr(self.backend, "_legacy_linux_update", None)
                if callable(legacy_check) and legacy_check(old):
                    from .deferred import prepare as defer_update

                    if defer_update(self, old, manifest):
                        return
            new = release_name(install_release(manifest))
            same_schema = False
            prepared_candidate: Version | None = None

            def prepare() -> Version:
                nonlocal prepared_candidate, same_schema
                if prepared_candidate is not None:
                    return prepared_candidate
                with self._phase(f"Downloading {new}"):
                    candidate = resume.candidate if resume is not None else self.backend.stage(manifest, self.root, self.data)
                with self._phase("Checking it"):
                    self.backend.validate_candidate(candidate, self.data, realm)
                    same_schema = schema_unchanged(self.backend, old, candidate, realm)
                prepared_candidate = candidate
                return candidate

            def back_up(version: Version, data: Path, selected_realm: dict) -> dict:
                with self._phase("Backing up your workspace"):
                    return self.backend.backup(version, data, selected_realm)

            def migrate(candidate: Version, data: Path, _realm: dict) -> None:
                with self._phase("Updating your workspace"):
                    self.backend.upgrade(candidate, data)
                    # upgrade owns its temporary daemon; return ownership to the
                    # selected login service before switching versions.
                    self.backend.stop(candidate, data)

            def select(candidate: Version) -> None:
                switch(self.root, candidate)

            def activate(candidate: Version, data: Path, selected_realm: dict) -> None:
                with self._phase("Finishing up." if self.managed_by == "pinokio" else f"Starting {new}"):
                    self.backend.register(candidate, data)
                    if self.managed_by != "pinokio":
                        self._observe_autostart()
                    self.outcomes["startup"] = "configured; readiness not confirmed"
                    if self.managed_by != "pinokio":
                        self.backend.start(candidate, data)
                if self.managed_by != "pinokio":
                    with self._phase(f"Checking {new} started"):
                        self.backend.verify(candidate, data, selected_realm["realm_id"],
                                            timeout=RUNTIME_READY_TIMEOUT)
                    self.outcomes["startup"] = "running and ready"
                elif self.backend.workspace(candidate, data)["realm_id"] != selected_realm["realm_id"]:
                    raise VerificationError("The installed workspace identity changed.")
                else:
                    self.outcomes["startup"] = "registered; Pinokio owns startup"
                try:
                    self.outcomes["skills"] = self.backend.sync_skills(candidate)
                except Exception:  # noqa: BLE001 - skill setup must never fail installation
                    self.say("Couldn't add Astrid's skill to your agents; see the log.")

            def select_old(previous: Version, _candidate: Version | None) -> None:
                if current(self.root) in (None, previous):
                    return  # the pointer never moved; nothing to re-publish
                if previous.root.parent == self.root / "versions":
                    switch(self.root, previous)
                else:
                    (self.root / "current").unlink(missing_ok=True)

            if realm is None:
                raise ValueError("The selected workspace identity is unavailable.")
            # Choose the workspace policy before constructing the transaction;
            # the shared runner receives its callbacks as concrete values.
            legacy_context = getattr(self.backend, "legacy_update_stop", None)
            if callable(legacy_context):
                with legacy_context(old, self.data, realm=realm):
                    pass  # Read-only refusal before even isolated staging.
            prepare()
            self._run_update_transaction(
                old, realm, prepare=prepare, stop=self._stop,
                switch_candidate=select, switch_old=select_old,
                activate=activate,
                activate_old=lambda previous, _data, selected_realm: self._activate(
                    previous, selected_realm["realm_id"]),
                backup=None if same_schema else back_up,
                migrate=None if same_schema else migrate, kind="migration",
                resume=resume,
            )
            backup_image = getattr(self, "_last_update_backup", None)
            if backup_image:
                self.say(f"A backup of your workspace is kept at {backup_image['root']}.")
            if resume is None:
                self._ready()
            return

        candidate_version: Version | None = None
        backup = None
        new = release_name(install_release(manifest))
        try:
            with self._phase(f"Downloading {new}"):
                candidate_version = self.backend.stage(manifest, self.root, self.data)
            if reinstall:
                with self._phase("Opening your workspace"):
                    realm = self.backend.attach_existing(candidate_version, self.data)
            else:
                with self._phase("Creating your workspace"):
                    realm = self.backend.create(candidate_version, self.data)
            apply_defaults = getattr(self.backend, "apply_default_packs", None)
            if apply_defaults is not None:
                apply_defaults(candidate_version)
            switch(self.root, candidate_version)
            with self._phase("Finishing up." if self.managed_by == "pinokio" else f"Starting {new}"):
                self.backend.register(candidate_version, self.data)
                if self.managed_by != "pinokio":
                    self._observe_autostart()
                self.outcomes["startup"] = "configured; readiness not confirmed"
                install_launcher(self.root)
                if self.managed_by != "pinokio":
                    self.backend.start(candidate_version, self.data)
            if self.managed_by != "pinokio":
                with self._phase(f"Checking {new} started"):
                    self.backend.verify(candidate_version, self.data, realm["realm_id"],
                                        timeout=RUNTIME_READY_TIMEOUT)
                self.outcomes["startup"] = "running and ready"
            else:
                self.outcomes["startup"] = "registered; Pinokio owns startup"
                # Creation/adoption/migration is verified through Runtime's
                # workspace API; Pinokio starts and checks the browser door.
                if self.backend.workspace(candidate_version, self.data)["realm_id"] != realm["realm_id"]:
                    raise VerificationError("The installed workspace identity changed.")
            try:
                self.outcomes["skills"] = self.backend.sync_skills(candidate_version)
            except Exception:  # noqa: BLE001 - skill setup must never fail installation
                self.say("Couldn't add Astrid's skill to your agents; see the log.")
            self.backend.finish(old, candidate_version, backup)
        except (Exception, KeyboardInterrupt) as failure:
            if is_lifecycle_refusal(failure):
                raise
            if candidate_version is not None:
                try:
                    self.backend.stop(candidate_version, self.data)
                    rollback_defaults = getattr(self.backend, "rollback_default_packs", None)
                    if rollback_defaults is not None:
                        rollback_defaults(None, candidate_version)
                except (Exception, KeyboardInterrupt) as cleanup:
                    if is_lifecycle_refusal(cleanup):
                        raise cleanup
                    failure.add_note(f"Stopping the failed installation also failed: {cleanup!r}")
            raise
        self._ready()


def new_version_id(manifest: dict) -> str:
    # A retry gets a fresh directory; incomplete/locked versions are never reused.
    # Source SHAs remain authoritative in manifest.json, not in the directory name.
    return version_id(uuid.uuid4().hex[:12])

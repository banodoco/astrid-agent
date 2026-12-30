"""The run receipt: what one install, update, repair or recovery run actually achieved.

``settle`` runs exactly once at the end of every such run, whichever way it
ends. It re-resolves the installation, reads the live Runtime's release at the
active data root and compares it with what the run was asked for. The result
is the only source of the terminal headline, of the exit code and of
``last-run.json`` (beside the installer's ``install.log``, which diagnostics
already read; never inside a program or data root). Exit 0 means the live release is the target.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

# Exit-code contract (ruled by M-INT on PR #319). The target follows the request:
# --update targets the manifest release; a plain install or repair (including
# Pinokio finishing an interrupted update) targets "the selected version is live
# and healthy". 0 = target reached (updated, already-current, repaired; a
# recovery that ends healthy is repaired with reason recovered-previous-version
# as detail); 3 = not updated, including a declined run and a recovery-only
# --update that leaves the release unchanged;
# 2 = setup consent required (kept: the bootstrap and journeys rerun with --yes);
# 1 = failed or rolled back. Readers: App public/install and install.ps1 pass
# the code through; the Pinokio launcher and the journey harness treat every
# non-zero code as "did not finish"; update_job's worker reads its job record,
# never this code. tests/test_update_from_field_states.py pins the mapping.
FORMAT = "astrid-last-run/v1"
RECORD = "last-run.json"
SUCCESS = ("updated", "already-current", "repaired")
EXIT_CODES = {"updated": 0, "already-current": 0, "repaired": 0,
              "not-updated": 3, "failed": 1, "rolled-back": 1}

PUBLIC_INSTALL_LINE = "curl -fsSL https://astrid.haus/install | sh"
PUBLIC_INSTALL_LINE_WINDOWS = "& ([scriptblock]::Create((irm https://astrid.haus/install.ps1)))"
# The hand-off sentence. The setup skill owns the words (astrid/packs/setup/docs/SKILL.md);
# this is the one copy in Agent code. scripts/render_readme.py imports it, and
# tests/test_handoff_sentence.py asserts it equals the skill's sentence.
HANDOFF_SENTENCE = "Next: set up generation with the astrid-setup skill."
# With --skills off there is no setup skill to hand off to. The command is on PATH only when
# --command is on; otherwise the run-astrid launcher in the install folder is the way in.
SCAN_HINT = "Next: run `astrid generate scan` to find your ComfyUI."
SCAN_HINT_LAUNCHER = "Next: run `./run-astrid generate scan` in Astrid's install folder to find your ComfyUI."
SCAN_HINT_LAUNCHER_WINDOWS = "Next: run `.\\run-astrid.cmd generate scan` in Astrid's install folder to find your ComfyUI."


def _repair_next() -> str:
    line = PUBLIC_INSTALL_LINE_WINDOWS if sys.platform == "win32" else PUBLIC_INSTALL_LINE
    return f"Next: run the repair command to stop it: {line}"


# A success whose target was reached, but where something the run also did did
# not finish. The exit code stays 0; the headline, its Next line and last-run.json
# (warnings) carry the same copy in the terminal and the App. Each phrase follows
# "but" in the first line, joined with "and" when a success has several.
WARNINGS: dict[str, dict[str, Any]] = {
    "skills-not-refreshed": {
        "phrase": "its skills couldn't be refreshed",
        "next": "Next: to refresh Astrid's skills, rerun the install line with --skills on (replace this flag in the Way back line).",
    },
    "other-copy-running": {
        "phrase": "another copy of Astrid is still running",
        "next": _repair_next,
    },
    "renderer-incomplete": {
        "phrase": "frame looks and renders are unavailable",
        "next": lambda: f"Next: repair the renderer by running the install line again (it rebuilds the missing packages): {_install_line()}",
    },
    "renderer-browser-missing": {
        "phrase": "timelines visualize and renders are unavailable",
        "next": lambda: f"Next: fetch Remotion's browser by running the install line again: {_install_line()}",
    },
}


# What a run that kept its release still wrote, for the already-current headline:
# it says "Nothing was changed" only when no step wrote anything.
REFRESHED = {
    "skills": "Astrid's skills for your agents were refreshed",
    "skills-removed": "Astrid's skills were removed from your agents",
}


def _install_line() -> str:
    return PUBLIC_INSTALL_LINE_WINDOWS if sys.platform == "win32" else PUBLIC_INSTALL_LINE


def _next_line(name: str) -> str:
    value = WARNINGS[name]["next"]
    return value() if callable(value) else value

# One line of copy for each reason. The terminal, diagnostics and App render these.
REASONS = {
    "self-update-too-old": "releases before 10 can't update from the App, so this one update needs the command.",
    "disk-space": "there isn't enough free disk space for the update.",
    "busy": "Astrid or another installer is busy; try again when it finishes.",
    "needs-repair": "something on this computer is out of step with the installed release; run the install line to repair it.",
    "other-runtime-running": "two copies of Astrid are running for the same workspace.",
    "windows-upgrade-unsupported": "upgrading from an earlier Windows version isn't supported yet.",
    "autostart-off": "start at sign-in is off, so this update has to run from a terminal.",
    "unsupported-service-manager": "in-app updates need user systemd 249 or newer on this Linux computer.",
    "acknowledgement-unknown": "the update was started, but Astrid can't confirm yet that it was accepted.",
    "legacy-update-record": "this update was started by an older Astrid, so this one can't continue it.",
    "pinokio-managed": "this Astrid is managed by Pinokio; use Pinokio's Update button.",
    "source-checkout": "this Astrid runs from source checkouts; update those instead.",
    "consent-required": "setup needs your consent; run the exact rerun command shown above.",
    "declined": "you declined the setup, so nothing was changed.",
    "recovered-previous-version": "an earlier update was interrupted and Astrid restored the version before it; run the same command again to update.",
    "runtime-not-running": "the new release was installed, but the running Astrid did not restart onto it.",
    "update-deferred": "the update is prepared and is waiting for the old Runtime's normal lifecycle to finish.",
    "refused": "the installer could not continue.",
    "error": "setup stopped with an error.",
    "installer-bug": "the installer finished without installing the new release. This is a bug in Astrid, not something you did.",
}


# The stable wire codes of the installer reason enum, exported as JSON for the App. This module holds the copy
# (REASONS); the published JSON Schema beside it (reasons.schema.json) holds the shape. The Agent test and the
# App's src/integrations/runtime/installerUpdateReasons.test.ts both check against that schema, so a reason added
# on one side only fails there (LA-4).
REASONS_FORMAT = "astrid-installer-reasons/v1"
REASONS_SCHEMA_PATH = Path(__file__).with_name("reasons.schema.json")


def reasons_schema() -> dict[str, Any]:
    """The published JSON Schema for the reason-table export (``REASONS_FORMAT``)."""
    return json.loads(REASONS_SCHEMA_PATH.read_text(encoding="utf-8"))


def reasons_json() -> str:
    """The reason enum as JSON: the wire codes the installer can emit and their one line of copy."""
    return json.dumps({"format": REASONS_FORMAT, "reasons": REASONS}, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class Request:
    """What the run was asked to achieve: ``target`` is the manifest release, when known."""
    mode: str
    target: int | None = None
    reason: str | None = None
    refused: bool = False
    target_source: str | None = None


@dataclass(frozen=True)
class Outcome:
    kind: str
    still: int | None
    start: int | None = None
    target: int | None = None
    reason: str | None = None
    mode: str = "install"
    log: str | None = None  # absolute path of install.log, named in the Details line
    warnings: tuple[str, ...] = ()
    # Where the target came from: "manifest" (the manifest named it), "activated"
    # (the manifest named none; the release this run activated) or "default".
    target_source: str | None = None
    # The installer log, shown last on a warned success; never inside a program root.
    details: str | None = None
    runtime_running: bool = False
    # The resolved --skills and --command choices, and the agent build (first 8 hex of its commit).
    skills: bool = True
    command: bool = True
    build: str | None = None
    # REFRESHED keys: what this run wrote although the release stayed the same.
    refreshed: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        if self.kind == "not-updated" and self.reason == "consent-required":
            return 2  # The bootstrap and journeys read 2 as "rerun with consent".
        return EXIT_CODES[self.kind]

    def headline(self) -> list[str]:
        lines = self._lines()
        if self.kind in SUCCESS and self.warnings:
            lines += [_next_line(name) for name in self.warnings]
            if self.details:
                lines.append(f"Details: {self.details}")
        if self.exit_code != 0:
            lines += next_steps(self.log, self.reason, runtime_running=self.runtime_running)
        return lines

    def _lines(self) -> list[str]:
        def release(value):
            return "an unknown release" if value is None else f"Release {value}"
        why = REASONS.get(self.reason or "installer-bug", REASONS["installer-bug"])
        # Only a success carries warnings; their phrases follow "but" in the first line.
        notes = (", but " + " and ".join(WARNINGS[name]["phrase"] for name in self.warnings)
                 if self.kind in SUCCESS and self.warnings else "")
        if self.kind == "updated":
            build = f" (build {self.build})" if self.build else ""
            if self.start is None:
                return [f"Astrid installed: {release(self.target)}{build}{notes}.", self._handoff()]
            return [f"Astrid updated: {release(self.start)} → {release(self.target)}{build}{notes}."]
        if self.kind == "already-current":
            if self.refreshed:
                wrote = "; ".join(REFRESHED[name] for name in self.refreshed)
                return [f"Astrid is already up to date ({release(self.still)}){notes}. {wrote}; nothing else was changed."]
            return [f"Astrid is already up to date ({release(self.still)}){notes}. Nothing was changed."]
        if self.kind == "repaired":
            lines = [f"Astrid is installed and running ({release(self.still)}){notes}."]
            if self.reason == "recovered-previous-version":
                lines.append("An earlier update was interrupted; Astrid restored the version before it. "
                             "Run the command with --update to update.")
            return lines
        if self.kind == "not-updated":
            if self.still is None and self.start is None:
                first = "Astrid was NOT installed."
            else:
                first = f"Astrid did NOT update. It is still {release(self.still)}"
                first += f"; {release(self.target)} is available." if self.target is not None else "."
            # Only a run that installed nothing may say nothing was changed: a release that was
            # installed but is not running is a change.
            safe = ("Your projects are safe. The prepared update is kept for your next normal start."
                    if self.reason == "update-deferred" else
                    "Your projects are safe." if self.reason == "runtime-not-running"
                    else "Your projects are safe — nothing was changed.")
            return [first, f"Why: {why}", safe]
        if self.kind == "rolled-back":
            return ["Astrid did NOT update: the new version didn't start.",
                    f"Astrid went back to {release(self.still)}. Your projects are unchanged.",
                    "Run the same command again. If it fails twice, do the next step."]
        if self.still is None and self.start is None:
            # A fresh install that failed has nothing to update; it was not installed.
            return [f"Astrid was NOT installed: {why}", "Setup did not finish; some downloaded files may remain."]
        still = "Setup did not finish; some downloaded files may remain." if self.still is None else f"Astrid is still {release(self.still)}."
        return [f"Astrid did NOT update: {why}", still]

    def _handoff(self) -> str:
        if self.skills:
            return HANDOFF_SENTENCE
        if self.command:
            return SCAN_HINT
        return SCAN_HINT_LAUNCHER_WINDOWS if sys.platform == "win32" else SCAN_HINT_LAUNCHER

    def record(self) -> dict:
        return {"format": FORMAT, **asdict(self), "exit_code": self.exit_code,
                "reason_line": REASONS.get(self.reason) if self.reason else None,
                "headline": self.headline()[0], "finished_at": int(time.time())}


# The support line: only for a bug in Astrid or an unexplained error.
NEXT_STEP = "Next: open astrid.haus > Settings > Updates > Download diagnostics, and send it to support."

# One next action for each reason; every reason has its own, and only
# installer-bug and error send the person to support.
NEXT_STEPS = {
    "self-update-too-old": "Next: run the install command once; after that Update now works.",
    "disk-space": "Next: free up at least the amount named above, then run the same command again.",
    "busy": "Next: quit the other Astrid window (or let the other installer finish), "
            "then run the same command again.",
    "needs-repair": "Next: run the install command without --update to repair this installation, "
                    "then update again.",
    "other-runtime-running": "Next: stop the other Astrid, then run the same command again.",
    "windows-upgrade-unsupported": "Next: this Windows version can't be upgraded this way. "
                                   "Open astrid.haus > Settings > Updates > Download diagnostics "
                                   "to see what is installed.",
    "autostart-off": "Next: run the update command from a terminal. It updates Astrid and starts it, "
                     "and your choice stays off.",
    "unsupported-service-manager": "Next: run the update command from a terminal instead.",
    "acknowledgement-unknown": "Next: wait a minute, then run the same update command again. It checks the "
                               "earlier attempt before starting a new one.",
    "legacy-update-record": "Next: run the update command from a terminal to start a fresh update.",
    "pinokio-managed": "Next: use the Update button in Pinokio.",
    "source-checkout": "Next: update the source checkout, then run the same command again.",
    "consent-required": "Next: run the install command again and accept the setup choices, "
                        "or answer the prompts.",
    "declined": "Next: nothing to do. To install later, run the install command again "
                "and accept the setup choices.",
    "recovered-previous-version": "Next: Run the same command again to finish updating.",
    "runtime-not-running": "Next: run the same command again so Astrid restarts on the new release.",
    "update-deferred": "Next: after the old Runtime exits normally, start Astrid with the astrid command to continue the prepared update.",
    "refused": "Next: fix what the message above names, then run the same command again.",
    "error": NEXT_STEP,
    "installer-bug": NEXT_STEP,
}


def next_step(reason: str | None) -> str:
    """The next action for ``reason``; an unknown or missing reason is an installer bug."""
    return NEXT_STEPS.get(reason or "installer-bug", NEXT_STEPS["installer-bug"])


CONSOLE_DETAILS = "Details: see the error in this window."


def next_steps(log: str | Path | None = None, reason: str | None = None, *,
               runtime_running: bool = False) -> list[str]:
    """The two closing lines of every non-zero outcome; the one place they are written.

    The Next line is ``reason``'s own action (``next_step``).

    ``log`` is the absolute install.log this run wrote. When the run could not
    use it safely (before selection, or a log inside a selected root), the
    diagnostics went to this window instead, and the line says so.
    """
    action = next_step(reason)
    if not runtime_running and "Settings > Updates" in action:
        action = "Next: run the same command again; if it fails again, send the error and install log to support."
    return [action, f"Details: {Path(log).absolute()}" if log else CONSOLE_DETAILS]


# Refusals that name their own reason on the exception; the enum (REASONS) is their only source of copy.
NAMED_REFUSAL_REASONS = frozenset({"autostart-off", "needs-repair"})
# Refusals recognised by their message: boundary_handoff refuses a Windows upgrade before any stop.
MESSAGE_REFUSAL_REASONS = frozenset({"windows-upgrade-unsupported"})


def _refusal_reason(failure: BaseException | None) -> str | None:
    """The reason of a failure that refused before any change (not-updated, exit 3), or None."""
    if failure is None:
        return None
    named = getattr(failure, "reason", None)
    if named in NAMED_REFUSAL_REASONS:
        return named
    reason = reason_of(failure)
    return reason if reason in MESSAGE_REFUSAL_REASONS else None


def reason_of(failure: BaseException | None) -> str:
    """Map a run's failure to the reason enum; unknown failures are errors, never success."""
    from .core import BackupSpaceError, RuntimeOperationError, is_lifecycle_refusal

    if failure is None:
        return "installer-bug"
    named = getattr(failure, "reason", None)
    if named in NAMED_REFUSAL_REASONS:
        return named
    message = str(failure)
    if isinstance(failure, BackupSpaceError):
        return "disk-space"
    if isinstance(failure, BlockingIOError) or "busy" in message.lower() or "Finish or cancel" in message:
        return "busy"
    if isinstance(failure, RuntimeOperationError) and is_lifecycle_refusal(failure):
        return "busy"
    if "earlier Windows version" in message:
        return "windows-upgrade-unsupported"
    if "Pinokio" in message:
        return "pinokio-managed"
    if "source checkouts" in message:
        return "source-checkout"
    if "repair" in message.lower():
        return "needs-repair"
    if isinstance(failure, ValueError):
        return "refused"
    return "error"


def _live(state) -> int | None:
    if state is None:
        return None
    if state.kind == "pinokio":
        return state.selected_release  # Pinokio starts the Runtime; there is no live owner to ask.
    return state.live_release


def _selected_build(state) -> tuple[str, str] | None:
    """Return the source pins for the selected version when its manifest is readable."""
    version = getattr(state, "selected_version", None) if state is not None else None
    root = getattr(version, "root", None)
    if not isinstance(root, Path):
        return None
    try:
        from .core import read_json

        manifest = read_json(root / "manifest.json")
        return tuple(manifest[component]["sha"] for component in ("agent", "runtime"))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def receipt_warnings(outcomes: dict | None) -> tuple[str, ...]:
    """The warnings a settled run's own steps raised; they never change the exit code."""
    skills = (outcomes or {}).get("skills")
    renderer = (outcomes or {}).get("renderer")
    warnings = []
    if isinstance(skills, dict) and not skills.get("ok"):
        warnings.append("skills-not-refreshed")
    if isinstance(renderer, dict) and not renderer.get("ok"):
        warnings.append("renderer-browser-missing" if renderer.get("reason") == "browser" else "renderer-incomplete")
    return tuple(warnings)


def receipt_refreshed(outcomes: dict | None) -> tuple[str, ...]:
    """What a successful skill sync wrote (REFRESHED keys); a failed or empty sync wrote nothing to report."""
    skills = (outcomes or {}).get("skills")
    if not isinstance(skills, dict) or not skills.get("ok"):
        return ()
    if skills.get("destinations"):
        return ("skills",)
    return ("skills-removed",) if skills.get("removed") else ()


def _safe_refusal(failure: BaseException) -> bool:
    from .core import is_lifecycle_refusal

    return is_lifecycle_refusal(failure)


def journal_before_stop(path: Path, started: dict | None) -> bool:
    """Whether the update journal at ``path`` shows the run never reached the old Runtime's stop.

    ``started`` is the journal this run found when it began. True only when there is no journal, a
    ``staged`` one (the stop intent was never recorded), the run's own stop refusal (``complete`` with
    ``stop_refused``), or a terminal journal this run left as it found it. Any other journal (a stop
    intent, stopped or later, a recovery, or a rollback this run made) means the install may have changed.
    An unreadable journal is never proof that nothing changed.
    """
    from .core import TERMINAL_STEPS, read_json

    try:
        journal = read_json(path)
    except (OSError, ValueError):
        return False
    if not journal:
        return True
    step = journal.get("step")
    if step == "staged" or (step == "complete" and journal.get("outcome") == "stop_refused"):
        return True
    started = started if isinstance(started, dict) else {}
    return (step in TERMINAL_STEPS and started.get("step") == step
            and started.get("operation_id") == journal.get("operation_id"))


def settle(request: Request, before, resolver, *, failure: BaseException | None = None,
           rolled_back: bool = False, warnings: tuple[str, ...] = (),
           details: str | None = None, before_stop: bool = True,
           refreshed: tuple[str, ...] = ()) -> Outcome:
    """Observe the world after a run and classify it against the request.

    ``before_stop`` is False when the update journal shows the run went past the old Runtime's stop
    (``journal_before_stop``): a Runtime refusal after that point is failed or rolled-back, never
    "not updated, nothing changed".
    """
    try:
        after = resolver()
    except Exception:  # noqa: BLE001 - an unreadable installation is an observation
        after = None
    live = _live(after)
    runtime_running = after is not None and after.live_release is not None
    # A plain install or repair that recovered an interrupted update is a repair. The pointer is
    # not its start when no live owner was observed; --update keeps its own receipt rule.
    recovered = request.reason == "recovered-previous-version" and request.mode != "update"
    start = _live(before)
    if start is None and before is not None and before.kind not in {"none"} and not recovered:
        start = before.selected_release
    target = request.target
    source = request.target_source
    if failure is None and request.reason == "update-deferred":
        return Outcome("not-updated", live if live is not None else start, start, target, request.reason,
                       request.mode, target_source=source, runtime_running=runtime_running)
    others = [r for r in (getattr(after, "live_runtimes", ()) or ()) if r.alive and not r.selected]
    refusal = _refusal_reason(failure)
    if refusal is not None:
        # Refused before any stop, journal or copy (a Windows upgrade, autostart-off, or a malformed
        # saved choice found at admission): nothing was changed, so a refusal that keeps its own reason.
        request, failure = replace(request, refused=True, reason=refusal), None
    if failure is not None and request.mode == "update" and before_stop and _safe_refusal(failure):
        # Runtime refused the stop safely before the old Runtime stopped (nothing destroyed): a refusal that
        # keeps its own reason (busy), never relabelled as other-runtime-running. After the stop (a rollback's
        # candidate stop, or a recovery of an interrupted update) the same refusal is failed or rolled-back.
        request, failure = replace(request, refused=True, reason=reason_of(failure)), None
    if failure is not None:
        kind = "rolled-back" if rolled_back else "failed"
        return Outcome(kind, live if live is not None else start, start, target, reason_of(failure), request.mode,
                       target_source=source, runtime_running=runtime_running)
    if request.refused:
        # Refused before any work: nothing was changed, whatever else is running.
        reason: str | None = request.reason or "other-runtime-running"
        return Outcome("not-updated", live if live is not None else start, start, target, reason, request.mode,
                       target_source=source, runtime_running=runtime_running)
    # A second live Runtime is a warning on a success, and a refusal otherwise.
    success_warnings = tuple(warnings) + (("other-copy-running",) if others else ())
    if request.mode == "update":
        # --update: the target is the manifest release, or the activated release when the manifest names none.
        if live is not None and target is not None and live == target:
            before_build, after_build = _selected_build(before), _selected_build(after)
            unchanged = start == target if before_build is None or after_build is None else before_build == after_build
            kind = "already-current" if unchanged else "updated"
            return Outcome(kind, live, start, target, None, request.mode, warnings=success_warnings,
                           target_source=source, details=details, runtime_running=runtime_running,
                           refreshed=tuple(refreshed))
    elif live is not None and after is not None and live == after.selected_release:
        # A plain install or repair (including Pinokio finishing an interrupted
        # update): the target is "the selected version is live and healthy".
        # A recovery that ends healthy is repaired; its reason stays as detail.
        kind = "repaired" if recovered or start == live else "updated"
        return Outcome(kind, live, start, live, request.reason, request.mode, warnings=success_warnings,
                       target_source=source, details=details, runtime_running=runtime_running,
                       refreshed=tuple(refreshed))
    if others:
        reason = request.reason or "other-runtime-running"
        return Outcome("not-updated", live if live is not None else start, start, target, reason, request.mode,
                       target_source=source, runtime_running=runtime_running)
    reason = request.reason
    if reason is None:
        # The selected version advanced but the live Runtime did not follow it.
        selected = after.selected_release if after is not None else None
        reason = ("runtime-not-running" if selected is not None and selected != start
                  and selected == (target if request.mode == "update" else selected) else "installer-bug")
    return Outcome("not-updated", live if live is not None else start, start, target, reason, request.mode,
                   target_source=source, runtime_running=runtime_running)


def clear_record(path: Path) -> None:
    """Remove a previous run's receipt at the start of a run, so it can never outlive it.

    Only Astrid's own regular, single-link record is removed.
    """
    try:
        info = os.lstat(path)
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and read_record(path) is not None:
            os.unlink(path)
    except (OSError, ValueError):
        pass


def write_record(path: Path, outcome: Outcome, *protected: Path, run: dict | None = None) -> Path | None:
    """Write the receipt; never into a protected program or data root."""
    from .core import absolute, write_json

    try:
        path = absolute(path)
        if any(path.is_relative_to(absolute(root)) for root in protected):
            return None
        write_json(path, {**outcome.record(), **(run or {})})
        return path
    except (OSError, ValueError, TypeError):
        return None


def read_record(path: Path) -> dict | None:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) and value.get("format") == FORMAT else None

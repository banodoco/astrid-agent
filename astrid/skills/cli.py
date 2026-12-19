"""CLI for ``python3 -m astrid skills``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from astrid.core.cli_choices import RecoverableArgumentParser, add_choice_arg
from astrid.installer.choices import resolve_choices
from astrid.core.contracts.errors import AstridError

from . import check as check_fn
from . import doctor as doctor_fn
from . import install as install_fn
from . import list_state
from . import disable_owned, sync as sync_fn
from . import uninstall as uninstall_fn
from .harnesses import ADAPTERS

HARNESS_CHOICES = ("claude", "codex", "hermes", "all")
_DEVELOPER_HELP = (
    "Also install the developer skills (developing-astrid, fast-iteration, releasing) "
    "and keep them on later syncs; undo with `skills uninstall --developer`."
)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 2
    try:
        return int(handler(args))
    except (KeyError, FileExistsError, ValueError, RuntimeError) as exc:
        raise AstridError(str(exc), recovery_command="check --help for usage and try again") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = RecoverableArgumentParser(
        prog="python3 -m astrid skills",
        description="Install the Astrid skills layer into supported agent harnesses (claude, codex, hermes).",
        formatter_class=argparse.RawTextHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command")

    list_parser = subparsers.add_parser("list", help="List installable packs and per-harness install state.")
    list_parser.add_argument("--json", action="store_true")
    list_parser.set_defaults(handler=_cmd_list)

    install_parser = subparsers.add_parser("install", help="Install pack(s) into harness(es).")
    install_parser.add_argument("pack", nargs="?", help="Pack id, or omit with --all.")
    install_parser.add_argument("--skill", action="append", default=[])
    install_parser.add_argument("--all-skills", action="store_true")
    install_parser.add_argument("--all", action="store_true", help="Install every available pack.")
    install_parser.add_argument("--developer", action="store_true", help=_DEVELOPER_HELP)
    add_choice_arg(install_parser, "--harness", values=HARNESS_CHOICES, action="append", help="One or more harnesses (default: all).")
    add_choice_arg(install_parser, "--mechanism", values=("symlink", "copy", "external-dir"), help="Skill link or managed-copy mechanism (external-dir is Hermes-only).")
    add_choice_arg(install_parser, "--skills", values=("on", "off"))
    add_choice_arg(install_parser, "--skill-copies", values=("on", "off"))
    install_parser.add_argument("--force", action="store_true", help="Overwrite existing non-symlink targets.")
    install_parser.add_argument("--dry-run", action="store_true")
    install_parser.add_argument("--json", action="store_true")
    install_parser.set_defaults(handler=_cmd_install)

    uninstall_parser = subparsers.add_parser("uninstall", help="Remove pack(s) from harness(es).")
    uninstall_parser.add_argument("pack", nargs="?")
    uninstall_parser.add_argument("--skill", action="append", default=[])
    uninstall_parser.add_argument("--all-skills", action="store_true")
    uninstall_parser.add_argument("--all", action="store_true")
    uninstall_parser.add_argument(
        "--developer", action="store_true",
        help="Unlink the developer skills; developing-astrid stays in the default view.",
    )
    add_choice_arg(uninstall_parser, "--harness", values=HARNESS_CHOICES, action="append")
    uninstall_parser.add_argument("--dry-run", action="store_true")
    uninstall_parser.add_argument("--json", action="store_true")
    uninstall_parser.set_defaults(handler=_cmd_uninstall)

    sync_parser = subparsers.add_parser(
        "sync", aliases=["update"],
        help="Link the gateway skill + regenerate its pack registry into every detected harness; prune orphans.",
    )
    sync_parser.add_argument("pack", nargs="?")
    sync_parser.add_argument("--skill", action="append", default=[])
    add_choice_arg(sync_parser, "--mechanism", values=("symlink", "copy", "external-dir"))
    add_choice_arg(sync_parser, "--skills", values=("on", "off"))
    add_choice_arg(sync_parser, "--skill-copies", values=("on", "off"))
    sync_parser.add_argument(
        "--deep",
        action="store_true",
        help="Also link every main skill and extra (alias: --all).",
    )
    sync_parser.add_argument("--all", action="store_true", dest="deep", help="Alias for --deep.")
    sync_parser.add_argument("--developer", action="store_true", help=_DEVELOPER_HELP)
    sync_parser.add_argument(
        "--check",
        action="store_true",
        help="Dry-run drift report only; make no changes and exit non-zero if drift exists.",
    )
    add_choice_arg(sync_parser, "--harness", values=HARNESS_CHOICES, action="append")
    sync_parser.add_argument("--force", action="store_true")
    sync_parser.add_argument("--dry-run", action="store_true")
    sync_parser.add_argument("--json", action="store_true")
    sync_parser.set_defaults(handler=_cmd_sync)

    doctor_parser = subparsers.add_parser("doctor", help="Verify symlinks, fenced block, frontmatter, and lint.")
    doctor_parser.add_argument("--json", action="store_true")
    doctor_parser.add_argument(
        "--heal",
        action="store_true",
        help="Rewrite the state file from filesystem reality where they disagree.",
    )
    doctor_parser.set_defaults(handler=_cmd_doctor)

    return parser


def _cmd_list(args: argparse.Namespace) -> int:
    report = list_state()
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    detected = ", ".join(report["detected"]) or "(none)"
    print(f"detected harnesses: {detected}")
    if any(item["harnesses"]["hermes"].get("visibility") for item in report["packs"]):
        print("hermes: external-dir: all skills visible")
    for item in report["packs"]:
        states = []
        for harness in ADAPTERS:
            entry = item["harnesses"][harness]
            if entry.get("drift"):
                mark = "~"
            elif entry["installed"]:
                mark = "x"
            elif entry["detected"]:
                mark = "-"
            else:
                mark = " "
            states.append(f"{harness}[{mark}]")
        flags = ", ".join(f"{name}: " + "/".join(flag for flag in ("selected" if entry.get("selected") else "", "outdated" if entry.get("outdated") else "") if flag) for name, entry in item["harnesses"].items() if entry.get("selected") or entry.get("outdated"))
        print(f"  {item['id']:<12} {' '.join(states)}  {item['short_description']}" + (f" ({flags})" if flags else ""))
    return 0


def _resolve_packs(args: argparse.Namespace) -> list[str] | None:
    if getattr(args, "developer", False):
        if args.pack or getattr(args, "all", False):
            raise AstridError(
                "--developer selects the developer skills; do not combine it with a pack or --all",
                recovery_command="run `skills install --developer` or `skills uninstall --developer` alone",
            )
        return None
    if getattr(args, "all", False):
        return None
    if not args.pack:
        raise AstridError("specify a pack id or pass --all", recovery_command="specify a pack id or pass --all to install/uninstall all packs")
    return [args.pack]


def _resolve_harness_arg(args: argparse.Namespace) -> list[str] | None:
    raw = getattr(args, "harness", None) or []
    if not raw or "all" in raw:
        return None
    return list(raw)


def _cmd_install(args: argparse.Namespace) -> int:
    enabled, mechanism = _skill_policy(args)
    if not enabled:
        rc = _emit_report(disable_owned(dry_run=args.dry_run), args)
        _save_explicit_skill_policy(args)
        return rc
    pack_ids = _resolve_packs(args)
    harness_names = _resolve_harness_arg(args)
    report = install_fn(
        pack_ids=pack_ids,
        harness_names=harness_names,
        mechanism=mechanism,
        force=args.force,
        dry_run=args.dry_run,
        skill_names=args.skill, all_skills=args.all_skills,
        developer=args.developer,
    )
    rc = _emit_report(report, args)
    _save_explicit_skill_policy(args)
    return rc


def _cmd_uninstall(args: argparse.Namespace) -> int:
    pack_ids = _resolve_packs(args)
    harness_names = _resolve_harness_arg(args)
    report = uninstall_fn(pack_ids=pack_ids, harness_names=harness_names, dry_run=args.dry_run, skill_names=args.skill, all_skills=args.all_skills, developer=args.developer)
    return _emit_report(report, args)


def _cmd_sync(args: argparse.Namespace) -> int:
    if getattr(args, "check", False):
        report = check_fn(deep=args.deep)
        return _emit_check_report(report, args)
    enabled, mechanism = _skill_policy(args)
    if not enabled:
        rc = _emit_report(disable_owned(dry_run=args.dry_run), args)
        _save_explicit_skill_policy(args)
        return rc
    pack = getattr(args, "pack", None)
    if args.developer and pack:
        raise AstridError(
            "--developer syncs every skill plus the developer skills; do not combine it with a pack",
            recovery_command="run `skills sync --developer` without a pack",
        )
    skill_names = getattr(args, "skill", [])
    if skill_names and not pack:
        raise AstridError(
            "--skill requires a pack",
            recovery_command="specify a pack id before --skill",
        )
    refresh = None
    if pack:
        from . import _units
        units = _units([pack], skill_names, not bool(skill_names))
        refresh = {unit.skill_id for unit in units}
    report = sync_fn(
        refresh_ids=refresh,
        refresh_selected_only=bool(pack and not skill_names),
        harness_names=_resolve_harness_arg(args),
        mechanism=mechanism,
        force=args.force,
        deep=args.deep,
        dry_run=args.dry_run,
        developer=args.developer,
    )
    rc = _emit_report(report, args)
    broken = report.get("broken_links", [])
    if not args.json:
        _print_link_summary(report.get("links", {}))
        _print_warnings(report.get("warnings", []))
        for entry in broken:
            _print_broken_link(entry)
    _save_explicit_skill_policy(args)
    # Broken source links are reported above; they do not invalidate a sync
    # that successfully wrote the requested view.
    return rc


def _skill_policy(args: argparse.Namespace) -> tuple[bool, str]:
    """Resolve explicit skill flags over the saved installer choice."""
    saved: dict = {}
    try:
        from astrid.installer.service import LABEL, install_selection

        record = json.loads(install_selection(Path.home(), sys.platform).read_text(encoding="utf-8"))
        if isinstance(record, dict) and record.get("owner") == LABEL:
            value = record.get("choices")
            if isinstance(value, dict):
                saved = value
    except (OSError, ValueError, TypeError):
        pass
    explicit_skills = getattr(args, "skills", None)
    explicit_copies = getattr(args, "skill_copies", None)
    choices = resolve_choices(
        explicit={
            **({"skills": explicit_skills == "on"} if explicit_skills is not None else {}),
            **({"skill_copies": explicit_copies == "on"} if explicit_copies is not None else {}),
        },
        saved=saved,
        existing_install=bool(saved),
    )
    enabled = True if getattr(args, "developer", False) else choices["skills"]
    copies = choices["skill_copies"]
    requested = getattr(args, "mechanism", None)
    mechanism = requested or ("copy" if copies else "symlink")
    return bool(enabled), mechanism


def _save_explicit_skill_policy(args: argparse.Namespace) -> None:
    """Save explicit skill flags into an existing Astrid install record."""
    if getattr(args, "dry_run", False):
        return
    explicit = {}
    for name, value in (("skills", getattr(args, "skills", None)),
                        ("skill_copies", getattr(args, "skill_copies", None))):
        if value is not None:
            explicit[name] = value == "on"
    if not explicit:
        return
    try:
        from astrid.installer.service import LABEL, install_selection, read_json, write_json

        path = install_selection(Path.home(), sys.platform)
        record = read_json(path)
        if (record.get("owner") != LABEL or not record.get("program_root")
                or record.get("uninstalled")):
            return
        choices = record.get("choices")
        choices = dict(choices) if isinstance(choices, dict) else {}
        choices.update(explicit)
        record["choices"] = choices
        write_json(path, record)
    except (OSError, TypeError, ValueError):
        return


def _print_link_summary(links: dict) -> None:
    for harness, summary in links.items():
        print(
            f"[links] {harness}: {summary['checked']} links in {summary['files']} files, "
            f"{summary['broken']} broken"
        )


def _print_broken_link(entry: dict) -> None:
    print(
        f"  [broken link] {entry['harness']:<7} {entry['file']}:{entry['line']} "
        f"({entry['target']}) -> missing {entry['missing']}"
    )


def _print_warnings(warnings: list) -> None:
    for warning in warnings:
        where = " ".join(part for part in (warning.get("harness"), warning.get("pack")) if part)
        print(f"  [warn] {where + ': ' if where else ''}{warning['message']}")


def _emit_check_report(report: dict[str, Any], args: argparse.Namespace) -> int:
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        detected = ", ".join(report["detected"]) or "(none)"
        print(f"detected harnesses: {detected}")
        if report["registry_stale"]:
            print("  [drift] registry block in core/resources/skills/creative-work/references/packs.md is out of date")
        for entry in report["missing"]:
            print(f"  [drift] {entry['harness']:<7} {entry['pack']:<14} not linked")
        for entry in report["stale_links"]:
            print(f"  [drift] {entry['harness']:<7} {entry['link']:<14} stale link (pack gone)")
        _print_link_summary(report.get("links", {}))
        for entry in report.get("broken_links", []):
            _print_broken_link(entry)
        if not report["has_drift"]:
            print("clean: registry current and all links present")
    return 1 if report["has_drift"] else 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    report = doctor_fn(heal=getattr(args, "heal", False))
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        detected = ", ".join(report["detected"]) or "(none)"
        print(f"detected: {detected}")
        for finding in report["lint"]:
            print(f"lint  {finding['pack']}: {finding['finding']}")
        for drift in report.get("drift", []):
            print(f"  [drift] {drift['harness']:<7} {drift['pack']:<12} {drift['message']}")
        for healed in report.get("healed", []):
            print(f"  [heal]  {healed['harness']:<7} {healed['pack']:<12} {healed['action']}")
        for entry in report["results"]:
            mark = "ok" if entry["ok"] else "FAIL"
            print(f"  [{mark}] {entry['harness']:<7} {entry['pack']:<12} {entry['message']}")
        _print_link_summary(report.get("links", {}))
        for entry in report.get("broken_links", []):
            _print_broken_link(entry)
        _print_warnings(report.get("warnings", []))
    failures = sum(1 for r in report["results"] if not r["ok"]) + len(report["lint"])
    failures += len(report.get("broken_links", []))
    # Drift not yet healed counts as a soft failure; healed drift does not.
    if not getattr(args, "heal", False):
        failures += len(report.get("drift", []))
    # Warnings (optional packs not linked, skipped external discovery) never fail.
    return 0 if failures == 0 else 1


def _emit_report(report: dict[str, Any], args: argparse.Namespace) -> int:
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    registry = report.get("registry")
    if registry is not None:
        state = "updated" if registry["changed"] else "ok"
        print(f"[registry] core/resources/skills/creative-work/references/packs.md pack block {state}")
    if not report["actions"]:
        if registry is None:
            print("no detected harnesses; nothing to do")
        return 0
    for action in report["actions"]:
        print(f"[{action['harness']}]")
        for step in action.get("steps", []):
            print(f"  {step['description']}")
        for key in ("removed", "preserved"):
            for path in action.get(key, []):
                print(f"  {key}: {path}")
        for key in ("outdated", "changed"):
            if key in action:
                print(f"  {key}: {', '.join(action[key]) or '(none)'}")
        if action.get("visibility"):
            print(f"  {action['visibility']}")
    for row in report.get("conflicts", []):
        print(f"  conflict [{row['harness']}]: {row.get('path', '')}: {row['reason']}")
    for row in report.get("ambiguous", []):
        if row not in report.get("conflicts", []):
            print(f"  preserved [{row['harness']}]: {row.get('path', '')}: {row['reason']}")
    return 0


__all__ = ["build_parser", "main"]


if __name__ == "__main__":  # pragma: no cover - exercised by the subprocess test
    raise SystemExit(main())

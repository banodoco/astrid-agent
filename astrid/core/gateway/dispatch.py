"""Focused dispatch for the product and operational gateway families."""

from __future__ import annotations

import time
from typing import Any

from astrid.core.contracts.errors import AstridError


def _installed_pack_ids() -> frozenset[str]:
    from .hivemind import installed_pack_ids

    return installed_pack_ids()


def _dispatch(raw: list[str]) -> int:
    from . import _print_entrypoint_help

    if not raw:
        _print_entrypoint_help()
        return 0

    first = raw[0]
    try:
        if first not in _CORE_ROUTE_NAMES:
            _register_installed_pack_routes()
        if first not in frozenset(_TOP_LEVEL_HANDLERS):
            raise AstridError(
                f"unknown command '{first}'",
                valid_options=sorted(_TOP_LEVEL_HANDLERS),
                recovery_command="astrid --help",
                state_snapshot={"command": first},
            )
        parser = _build_dispatch_parser()
        parsed, tail = parser.parse_known_args(raw)
        try:
            return int(parsed.handler(tail))
        except SystemExit as exc:
            # Nested product parsers use argparse's normal help/usage exit.
            # Keep the Python gateway boundary integer-returning while
            # preserving argparse's documented 0/2 status codes.
            return int(exc.code) if isinstance(exc.code, int) else 1
    finally:
        # Pack routes are request-local discovery results. Keeping them in the
        # process-global core table makes later help/tests depend on which
        # command happened to run first.
        _clear_dynamic_pack_routes()


def _top_level_commands() -> frozenset[str]:
    """Return the stable core gateway census, excluding pack routes."""
    return _CORE_ROUTE_NAMES


def _build_dispatch_parser() -> Any:
    import argparse

    parser = argparse.ArgumentParser(prog="astrid", add_help=False)
    sub = parser.add_subparsers(dest="command", required=True)
    for command, handler in _TOP_LEVEL_HANDLERS.items():
        command_parser = sub.add_parser(command, add_help=False)
        command_parser.set_defaults(handler=handler)
    return parser


def _dispatch_projects(args: list[str]) -> int:
    return _dispatch_product(["projects", *args])


def _dispatch_timelines(args: list[str]) -> int:
    if args and args[0] == "inspect":
        from astrid.packs.timeline.cli import offline_inspect_main
        return offline_inspect_main(args[1:])
    return _dispatch_product(["timelines", *args])


def _dispatch_media(args: list[str]) -> int:
    return _dispatch_product(["media", *args])


def _dispatch_skills(args: list[str]) -> int:
    from astrid.skills.cli import main
    return int(main(args))


def _dispatch_generate(args: list[str]) -> int:
    # The generation CLI owns every subcommand it defines except `list`, which
    # the registry listing serves (the CLI itself hands `list` to listing). The
    # set comes from the CLI's own parser, so it cannot drift. Empty or unknown
    # first words go to listing, whose parser reports them.
    from astrid.core.generation.cli import main as cli_main
    from astrid.core.generation.cli import subcommand_names
    dispatch_marks = None
    names = ()
    if "--job" not in args and args and args[0] not in {"-h", "--help", "list"}:
        dispatch_started = time.monotonic()
        names = subcommand_names()
        dispatch_ended = time.monotonic()
        dispatch_marks = (dispatch_started, dispatch_ended)
    if "--job" in args or (args and (args[0] in {"-h", "--help"} or (args[0] != "list" and args[0] in names))):
        main = cli_main
    else:
        from astrid.core.generation.listing import main

    if main is cli_main and dispatch_marks is not None and args and args[0] in {"image", "workflow", "script"}:
        from astrid.core.generation.cli import dispatch_timing

        with dispatch_timing(dispatch_marks):
            return main(args)
    return main(args)


def _dispatch_status(args: list[str]) -> int:
    """Observe workspace/Runtime/readiness without launcher or provisioning."""
    import argparse
    import json

    parser = argparse.ArgumentParser(prog="astrid status", description="Read-only workspace and Runtime status.")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--diagnostic", action="store_true", help="emit the strict C2 diagnostic document")
    parser.add_argument("--shared", action="store_true", help="redact the diagnostic for shared transport")
    if any(token in {"-h", "--help"} for token in args):
        parser.print_help()
        return 0
    parsed = parser.parse_args(args)
    from astrid.core.auth import contributor_key_present
    from astrid.core.gateway.diagnostics import collect_diagnostic
    from astrid.runtime_cli import RuntimeCLI, RuntimeCLIError
    from astrid.sdk.exceptions import ServiceUnavailableError
    from astrid.sdk.storage_root import resolve_runtime_data_root
    from astrid.sdk.timeline._common import TimelineEditError

    try:
        support_root = resolve_runtime_data_root()
        runtime = RuntimeCLI()
        diagnostic, workspace, status = collect_diagnostic(
            runtime,
            support_root=support_root,
            mode="shared" if parsed.shared else "local",
            command="status",
        )
    except (RuntimeCLIError, ModuleNotFoundError, ValueError) as exc:
        if isinstance(exc, ModuleNotFoundError):
            missing = exc.name or ""
            if missing != "runtime_protocol" and not missing.startswith("runtime_protocol."):
                raise
        payload = {
            "ok": False,
            "problem_code": getattr(exc, "code", "runtime_unavailable"),
            "error": str(exc),
            "effects": ["observe"],
            "authorization_required": False,
            "next_action": "run the Astrid install line again",
        }
        if parsed.diagnostic:
            from astrid.core.gateway.diagnostics import _failure_from, build_diagnostic
            code, boundary = _failure_from(exc)
            payload = build_diagnostic(
                mode="shared" if parsed.shared else "local",
                facts={},
                problem_code=code,
                failure_boundary=boundary,
                next_actions=[{
                    "commandId": "runtime-up",
                    "arguments": ["--data-root", "<redacted:path>"] if parsed.shared else [],
                    "effects": ["start-stop-local-service", "configure-install", "write-relocate-change-data"],
                    "authorizationRequired": True,
                    "executable": not parsed.shared,
                }],
            )
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 1
        if parsed.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print("Astrid status\nruntime: unavailable\nnext action: run the Astrid install line again")
        return 1
    if parsed.diagnostic:
        print(json.dumps(diagnostic, indent=2, sort_keys=True))
        return 0 if diagnostic["problemCode"] is None else 1
    from astrid.core.gateway.diagnostics import redact_for_shared
    from astrid.core.rendering.remotion_runtime import renderer_status
    renderer = renderer_status()
    workspace_data = redact_for_shared(dict(workspace.data)) if parsed.shared and workspace else (dict(workspace.data) if workspace else {})
    status_data = redact_for_shared(dict(status.data)) if parsed.shared and status else (dict(status.data) if status else {})
    no_runtime = workspace is None or status is None
    no_runtime_message = (
        "no Runtime is running for this data root; start one with "
        "`astrid-runtime up` or run the Astrid install line again"
    )
    payload = {
        "ok": bool(workspace and workspace.ok and status and status.ok),
        "workspace": workspace_data,
        "runtime": status_data,
        "readiness": {
            "workspace": "ready" if workspace and workspace.ok else "unavailable",
            "runtime": "ready" if status and status.ok else "unavailable",
            "compute_worker": "unavailable",
            "optional_contribution_auth": "local-present-unverified" if contributor_key_present() else "no-local-key",
        },
        "renderer": renderer,
        "effects": ["observe"],
        "authorization_required": False,
        "diagnostic": diagnostic,
    }
    if no_runtime:
        payload["error"] = no_runtime_message
        payload["next_action"] = "run astrid-runtime up, or run the Astrid install line again"
    if parsed.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print("Astrid status")
        for key, value in payload["readiness"].items():
            print(f"{key.replace('_', ' ')}: {value}")
        print(f"renderer: {renderer['detail']}")
        if payload["ok"]:
            try:
                from astrid.sdk.client import AstridClient
                with AstridClient.open_existing_from_launcher() as client:
                    current = client.projects.current()
                    project = current.data.get("project") if current.ok and isinstance(current.data, dict) else None
                    if isinstance(project, dict):
                        project_ref = project.get("slug") or project.get("project_id") or project.get("id")
                        print(f"project: {project_ref} (selected)")
                        from astrid.sdk.pagination import paged_rows
                        from astrid.sdk.timeline.revisions import RuntimeRevisions
                        project_rows = paged_rows(client.projects.list)
                        if project_rows is None:
                            print("recent: unavailable (project pagination incomplete)")
                        else:
                            recent = []
                            incomplete_timelines = False
                            revisions = RuntimeRevisions(client.timelines)
                            for recent_project in project_rows:
                                recent_project_id = recent_project.get("project_id") or recent_project.get("id") or recent_project.get("slug")
                                if not recent_project_id:
                                    continue
                                timeline_rows = paged_rows(
                                    client.timelines.list, str(recent_project_id), include_archived=False
                                )
                                if timeline_rows is None:
                                    incomplete_timelines = True
                                    continue
                                for timeline in timeline_rows:
                                    ref = timeline.get("timeline_id") or timeline.get("slug") or timeline.get("id")
                                    history = revisions.list(str(recent_project_id), str(ref), limit=1) if ref else None
                                    if history:
                                        label = recent_project.get("slug") or recent_project.get("name") or recent_project_id
                                        recent.append((history[0].created_at or "", label, ref, timeline.get("name") or ref,
                                                       str(recent_project_id)))
                            if incomplete_timelines:
                                print("recent: partial (timeline pagination incomplete)")
                            for edited, label, ref, name, owner in sorted(recent, reverse=True)[:3]:
                                print(f"recent: {edited}  {label}  {ref}  {name} · next: astrid timelines show {ref} --project {owner}")
                    else:
                        print("project: none selected — run `astrid projects list`")
            except (RuntimeCLIError, ServiceUnavailableError, TimelineEditError, OSError, ValueError):
                print("project: unavailable")
        if no_runtime:
            print(no_runtime_message)
        if not payload["ok"]:
            print("next action: run the Astrid install line again")
    return 0 if payload["ok"] else 1


def _dispatch_dev(args: list[str]) -> int:
    """Operator commands for developing against a running runtime: status, promote, cache, reclaim."""
    from astrid.core.gateway import dev_operator

    return dev_operator.main(args)


def _dispatch_doctor(args: list[str]) -> int:
    """Run a diagnostic, or the explicit bounded update-recovery front door."""
    import argparse
    import json
    import sys
    from pathlib import Path

    # Recovery is deliberately outside Runtime and the normal update route.
    # In particular, it must not turn an H4/H5 held operation into a retry:
    # the installer maintenance seam first produces a read-only plan, then
    # requires an explicit reviewed hash before it can make a new generation.
    if args and args[0] == "update-recovery":
        if any(token in {"-h", "--help"} for token in args[1:]):
            print(
                "usage: astrid doctor update-recovery --root PROGRAM_ROOT "
                "--data-root DATA_ROOT [--apply PLAN_SHA256]\n\n"
                "Plan data-preserving recovery of unresolved update evidence. The default is a\n"
                "read-only plan; --apply requires that plan's reviewed SHA-256 and never\n"
                "retries the prior update operation.\n\n"
                "options:\n"
                "  --root PROGRAM_ROOT       absolute managed program directory\n"
                "  --data-root DATA_ROOT     absolute workspace support directory\n"
                "  --apply PLAN_SHA256       apply the reviewed recovery plan\n"
                "  -h, --help                show this help\n"
            )
            return 0
        from astrid.installer.cli import main as installer_main

        return int(installer_main(["--update-recovery", *args[1:]]))

    parser = argparse.ArgumentParser(
        prog="astrid doctor",
        description="Read-only runtime health check.",
        epilog=("Recovery: astrid doctor update-recovery --root PROGRAM_ROOT "
                "--data-root DATA_ROOT [--apply PLAN_SHA256]"),
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--diagnostic", action="store_true", help="emit the strict C2 diagnostic document")
    parser.add_argument("--shared", action="store_true", help="redact the diagnostic for shared transport")
    parser.add_argument("--bundle", nargs="?", const="astrid-doctor.zip", metavar="PATH",
                        help="write a redacted support ZIP (default: astrid-doctor.zip)")
    if any(token in {"-h", "--help"} for token in args):
        parser.print_help()
        return 0
    parsed = parser.parse_args(args)
    support_root = None
    warning = None
    from astrid.runtime_cli import RuntimeCLI, RuntimeCLIError

    try:
        from astrid.core.gateway.diagnostics import collect_diagnostic
        from astrid.sdk.storage_root import resolve_runtime_data_root

        support_root = resolve_runtime_data_root()
        from astrid.installer.service import supervision_warning

        warning = supervision_warning(Path(support_root))
        diagnostic, _workspace, observed = collect_diagnostic(
            RuntimeCLI(),
            support_root=support_root,
            mode="shared" if parsed.shared else "local",
            command="doctor",
        )
        from astrid.core.gateway.diagnostics import redact_for_shared
        report = dict(redact_for_shared(dict(observed.data))) if parsed.shared and observed else (dict(observed.data) if observed else {"ok": False})
        result_code = observed.returncode if observed else 1
    except (RuntimeCLIError, ModuleNotFoundError, ValueError) as exc:
        if isinstance(exc, ModuleNotFoundError):
            missing = exc.name or ""
            if missing != "runtime_protocol" and not missing.startswith("runtime_protocol."):
                raise
        payload = {
            "ok": False,
            "problem_code": getattr(exc, "code", "runtime_unavailable"),
            "state": "runtime_unavailable",
            "next_action": "run the Astrid install line again",
            "effects": ["observe"],
            "authorization_required": False,
            "error": str(exc),
        }
        if warning:
            payload["warnings"] = [warning]
        if parsed.bundle:
            from astrid.core.gateway.doctor_bundle import write_bundle
            from astrid.sdk.storage_root import resolve_runtime_data_root

            if support_root is None:
                try:
                    support_root = resolve_runtime_data_root()
                except ValueError:
                    support_root = None
            destination = write_bundle(Path(parsed.bundle), payload, Path(support_root) if support_root else None)
            print(f"Astrid doctor bundle: {destination}")
            return 1
        if parsed.diagnostic:
            from astrid.core.gateway.diagnostics import _failure_from, build_diagnostic
            code, boundary = _failure_from(exc)
            payload = build_diagnostic(
                mode="shared" if parsed.shared else "local",
                facts={},
                problem_code=code,
                failure_boundary=boundary,
                next_actions=[{
                    "commandId": "runtime-up",
                    "arguments": ["--data-root", "<redacted:path>"] if parsed.shared else [],
                    "effects": ["start-stop-local-service", "configure-install", "write-relocate-change-data"],
                    "authorizationRequired": True,
                    "executable": not parsed.shared,
                }],
            )
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 1
        if parsed.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"Astrid doctor: {payload['error']}", file=sys.stderr)
            print(f"next action: {payload['next_action']}", file=sys.stderr)
            for item in payload.get("warnings", []):
                print(f"warning: {item}", file=sys.stderr)
        return 1
    report.setdefault("effects", ["observe"])
    report.setdefault("authorization_required", False)
    report.setdefault("ok", result_code == 0)
    report.setdefault("problem_code", diagnostic["problemCode"])
    report["diagnostic"] = diagnostic
    if warning:
        report["warnings"] = [*report.get("warnings", []), warning]
    if parsed.bundle:
        from astrid.core.gateway.doctor_bundle import write_bundle

        destination = write_bundle(Path(parsed.bundle), report, Path(support_root))
        print(f"Astrid doctor bundle: {destination}")
        return result_code
    if not parsed.shared:
        try:
            from astrid.sdk.storage_ownership import reclaim
            from astrid.sdk.storage_root import resolve_runtime_data_root as _data_root

            report["reclaimable_storage"] = reclaim(Path(_data_root()), dry_run=True)["reclaimable_bytes"]
        except (OSError, ValueError) as exc:
            report["reclaimable_storage"] = {"error": str(exc)}
    if not parsed.shared:
        try:
            from astrid.core.execution.host_log import host_log_section
            from astrid.core.rendering.node_pin import doctor_section
            from astrid.core.rendering.remotion_runtime import (
                remotion_install_problem,
                resolve_remotion_project_dir,
            )
            from astrid.sdk import visualize_cache
            from astrid.sdk.invocation import _visualize_cache_base
            from astrid.sdk.storage_root import resolve_runtime_data_root as _support_root

            support = _support_root()
            from astrid.core.execution.generic_host import executor_skip_section

            report["executor_skips"] = executor_skip_section()
            report["host_log"] = host_log_section(support)
            report["renderer_node"] = renderer_node = doctor_section(support)
            remotion_project = resolve_remotion_project_dir()
            remotion_problem = remotion_install_problem(remotion_project)
            report["renderer_remotion"] = {
                "status": "missing" if remotion_problem else "ok",
                "detail": remotion_problem or "locked Remotion packages and CLI are installed",
            }
            # Report-only: Codex is one optional image backend, so its
            # absence is surfaced with the paths checked, never a doctor fail.
            # Its own guard keeps an unreadable CODEX_HOME (for example a
            # PermissionError from Path.is_file) from skipping the
            # service-health, renderer-node and Remotion checks below.
            from astrid.core.generation.backends.codex import codex_readiness

            try:
                report["codex"] = codex_readiness()
            except (OSError, ValueError) as codex_exc:
                report["codex"] = {
                    "status": "error", "ok": False,
                    "binary": "unknown", "binary_source": "PATH",
                    "binary_present": False,
                    "auth_file": "unknown", "auth_home": "unknown",
                    "auth_present": False,
                    "detail": str(codex_exc), "fix": "",
                }
            service_rows = (report.get("runtime_health") or {}).get("services", [])
            if isinstance(service_rows, list):
                for service in service_rows:
                    if not isinstance(service, dict) or service.get("state") == "running":
                        continue
                    name = service.get("name") or "unnamed service"
                    reason = service.get("reason") or "no reason reported"
                    report["healthy"] = False
                    report["issues"] = [*report.get("issues", []),
                                        f"service {name}: state={service.get('state', 'unknown')}; reason: {reason}"]
                    result_code = 1
            if renderer_node.get("status") in ("mismatch", "broken"):
                report["healthy"] = False
                report["issues"] = [*report.get("issues", []), f"renderer node: {renderer_node['detail']}; fix: {renderer_node['fix']}"]
                result_code = 1
            if remotion_problem:
                report["healthy"] = False
                report["issues"] = [
                    *report.get("issues", []),
                    f"renderer Remotion: {remotion_problem}",
                ]
                result_code = 1
            report["visualize_cache"] = visualize_cache.cache_size(_visualize_cache_base())
        except (OSError, ValueError) as exc:
            report.setdefault("visualize_cache", {"error": str(exc)})
    compute_fact = diagnostic["facts"]["computeWorker"]
    if diagnostic["problemCode"] == "capability_unavailable":
        result_code = 1
    report["ok"] = result_code == 0
    if parsed.diagnostic:
        print(json.dumps(diagnostic, indent=2, sort_keys=True))
        return 0 if diagnostic["problemCode"] is None else 1
    if parsed.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        state = report.get("state", "ready") if isinstance(report, dict) else "ready"
        print(f"Astrid doctor\nstate: {state}")
        for warning in report.get("warnings", []):
            print(f"warning: {warning}")
        renderer_node = report.get("renderer_node")
        if renderer_node:
            print(f"renderer node: {renderer_node.get('status', 'unknown')} · {renderer_node.get('detail', '')}"
                  + (f"; fix: {renderer_node['fix']}" if renderer_node.get("fix") else ""))
        renderer_remotion_section = report.get("renderer_remotion")
        if renderer_remotion_section:
            print(
                f"renderer Remotion: {renderer_remotion_section.get('status', 'unknown')} · "
                f"{renderer_remotion_section.get('detail', '')}"
            )
        codex_section = report.get("codex") if isinstance(report, dict) else None
        if codex_section:
            print(
                f"codex: {codex_section.get('status', 'unknown')} · "
                f"binary {codex_section.get('binary', 'unknown')} · "
                f"auth {codex_section.get('auth_file', 'unknown')}"
                + (f"; fix: {codex_section['fix']}" if codex_section.get("fix") else "")
            )
        latch = ((report.get("astrid_observations") or {}).get("cleanupLatch") or {}).get("record") if isinstance(report, dict) else None
        if latch:
            from astrid.core.execution.process_group import describe_cleanup_latch
            print(describe_cleanup_latch(latch))
        if isinstance(report, dict) and report.get("recovery_action"):
            print(f"recovery action: {report['recovery_action']}")
    return result_code


def _dispatch_backup(args: list[str]) -> int:
    """Dispatch online backup, restore, export, and realm lifecycle routes."""
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(prog="astrid backup", add_help=False)
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="operation", required=False)
    create = sub.add_parser("create", add_help=False)
    create.add_argument("destination", nargs="?")
    create.add_argument("--out", dest="out", default=None)
    create.add_argument("--json", action="store_true")
    restore = sub.add_parser("restore", add_help=False)
    restore.add_argument("backup")
    restore.add_argument("destination", nargs="?")
    restore.add_argument("--destination", dest="destination_flag", default=None)
    restore.add_argument("--json", action="store_true")
    export = sub.add_parser("export", add_help=False)
    export.add_argument("--out", dest="out", default=None)
    export.add_argument("--json", action="store_true")
    tombstone = sub.add_parser("tombstone", add_help=False)
    tombstone.add_argument("--reason", default=None)
    tombstone.add_argument("--expected-version", type=int, default=None)
    tombstone.add_argument("--json", action="store_true")
    recover = sub.add_parser("recover", add_help=False)
    recover.add_argument("--expected-realm-id", required=True)
    recover.add_argument("--expected-version", type=int, required=True)
    recover.add_argument("--confirm", dest="confirmation", required=True)
    recover.add_argument("--json", action="store_true")
    purge = sub.add_parser("purge", add_help=False)
    purge.add_argument("confirmation")
    purge.add_argument("--json", action="store_true")

    if any(token in {"-h", "--help"} for token in args):
        parser.print_help()
        return 0
    parsed = parser.parse_args(args)
    if parsed.operation == "export" and parsed.out is not None:
        parser.error("backup export does not support --out; the SDK export API has no destination")
    json_mode = "--json" in args
    if parsed.operation is None:
        payload = {"ok": False, "state": "unavailable", "next_action": "run the Astrid install line again", "error": "backup operation is required"}
        if json_mode:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"Astrid backup: {payload['error']}", file=sys.stderr)
            print(f"next action: {payload['next_action']}", file=sys.stderr)
        return 1

    # Reject incomplete or contradictory commands before the launcher can
    # acquire Runtime ownership or start the service. Runtime remains the
    # authority for the actual backup and realm lifecycle effects.
    create_destination = None
    restore_destination = None
    if parsed.operation == "create":
        create_destination = parsed.destination or parsed.out
        if not create_destination:
            parser.error("backup create requires DESTINATION or --out")
    elif parsed.operation == "restore":
        if not parsed.backup:
            parser.error("backup restore requires BACKUP")
        restore_destination = parsed.destination_flag or parsed.destination
        if not restore_destination:
            parser.error("backup restore requires DESTINATION or --destination")
    elif parsed.operation == "tombstone":
        if parsed.expected_version is not None and parsed.expected_version < 1:
            parser.error("backup tombstone --expected-version must be positive")
    elif parsed.operation == "recover":
        if not parsed.expected_realm_id:
            parser.error("backup recover requires --expected-realm-id")
        if parsed.expected_version < 1:
            parser.error("backup recover --expected-version must be positive")
        required_confirmation = f"RECOVER {parsed.expected_realm_id}"
        if parsed.confirmation != required_confirmation:
            parser.error(f"backup recover requires --confirm {required_confirmation!r}")
    elif parsed.operation == "purge" and not parsed.confirmation:
        parser.error("backup purge requires a non-empty confirmation")

    try:
        from astrid.sdk.client import AstridClient
        from astrid.sdk.exceptions import ServiceUnavailableError
        from astrid.sdk.workspace_client import WorkspaceClientError

        # Backup is a workspace-service operation.  It must remain available
        # while the optional pack worker is busy/down and must not reconcile a
        # caller's source checkout or interpreter.
        with AstridClient.open_from_launcher(start_pack_host=False) as client:
            if parsed.operation == "create":
                result = client.create_backup(create_destination)
            elif parsed.operation == "restore":
                result = client.restore_backup(parsed.backup, restore_destination)
            elif parsed.operation == "export":
                result = client.export_realm()
            elif parsed.operation == "tombstone":
                result = client.tombstone_realm(reason=parsed.reason, expected_version=parsed.expected_version)
            elif parsed.operation == "recover":
                result = client.recover_realm(
                    expected_realm_id=parsed.expected_realm_id,
                    expected_version=parsed.expected_version,
                    confirmation=parsed.confirmation,
                    noninteractive=False,
                )
            else:
                result = client.purge_realm(parsed.confirmation)
    except ServiceUnavailableError as exc:
        payload = {
            "ok": False,
            "state": "unavailable",
            "next_action": exc.details.get(
                "next_action", "run the Astrid install line again"
            ),
            "error": str(exc),
        }
        print(json.dumps(payload, indent=2, sort_keys=True) if json_mode else f"Astrid backup: {payload['error']}\nnext action: {payload['next_action']}", file=None if json_mode else sys.stderr)
        return 1
    except WorkspaceClientError as exc:
        payload = {"ok": False, "error": exc.code, "detail": exc.message, "details": exc.details}
        print(json.dumps(payload, indent=2, sort_keys=True) if json_mode else f"Astrid backup: {exc.message}", file=None if json_mode else sys.stderr)
        return 1

    payload = {"ok": True, **(result if isinstance(result, dict) else dict(result))}
    print(json.dumps(payload, indent=2, sort_keys=True) if json_mode else f"Astrid backup: {parsed.operation} complete")
    return 0


def _dispatch_pack(pack: str, args: list[str]) -> int:
    """Run one installed pack's command: its own CLI first, else the runtime-mapped commands.

    A pack that ships a CLI claims its own route: ``astrid/packs/<pack>/cli.py`` exposing
    ``build_parser()`` and ``main(argv)`` owns ``astrid <pack> ...``, so its help and its exit codes
    are the pack's own. Packs without one keep the runtime-mapped commands (``PACK_COMMANDS``), and
    an installed pack that declares neither is reported as such rather than silently accepted.
    """
    from .hivemind import PACK_COMMANDS, dispatch

    cli = _pack_cli_main(pack)
    if cli is not None and not any(spec.pack == pack for spec in PACK_COMMANDS):
        return int(cli(args))
    return dispatch(pack, args)


def _pack_cli_main(pack: str):
    """The pack-owned CLI entrypoint for *pack*, or ``None`` when it ships no CLI of its own."""
    import importlib

    name = f"astrid.packs.{pack}.cli"
    try:
        module = importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if name == exc.name or name.startswith(f"{exc.name}."):
            return None
        raise
    main = getattr(module, "main", None)
    return main if callable(main) and hasattr(module, "build_parser") else None


def _dispatch_product(args: list[str]) -> int:
    if not args or args[0] != "timelines" or any(arg in {"-h", "--help"} for arg in args[1:]):
        return _dispatch_product_inner(args)

    import sys

    from astrid.sdk.command_timing import (
        TimingCollector,
        TimingOutput,
        command_started,
        timing_scope,
    )

    collector = TimingCollector(started=command_started())
    show_timings = "--timings" in args
    # Verification already owns a --timings flag; preserve its behavior.
    verify_timings = len(args) > 1 and ((args[1] == "check" and any(arg == "--at" or arg.startswith("--at=") for arg in args)) or (args[1] == "edit" and "--verify" in args))
    forwarded = args if verify_timings else [arg for arg in args if arg != "--timings"]
    output = TimingOutput(sys.stdout, collector, defer_success=True) if show_timings else sys.stdout
    try:
        with timing_scope(collector):
            result = _dispatch_product_inner(forwarded, output_stream=output)
    finally:
        if show_timings:
            output.finalize()
    if show_timings:
        for item in collector.snapshot():
            print(f"{item['stage']}: {item['seconds']:.3f}s", file=sys.stderr)
    return result


def _dispatch_product_inner(args: list[str], *, output_stream: Any = None) -> int:
    """Run one product-family command through the remote SDK boundary."""
    from astrid.core.cli.domain_product import PRODUCT_FAMILY_SET, run_product_family

    if not args:
        raise AstridError(
            "a product family is required",
            valid_options=sorted(PRODUCT_FAMILY_SET),
            recovery_command="astrid projects --help",
            state_snapshot={"command": "product"},
        )
    family, rest = args[0], args[1:]
    if family not in PRODUCT_FAMILY_SET:
        raise AstridError(
            f"unknown product command '{family}'",
            valid_options=sorted(PRODUCT_FAMILY_SET),
            recovery_command="astrid --help",
            state_snapshot={"command": family},
        )

    if any(token in {"-h", "--help"} for token in rest):
        return run_product_family(family, rest, client=None)

    from astrid.sdk.client import AstridClient

    try:
        if family == "tasks" and rest and rest[0] == "list":
            # Listing tasks is a pure read.  It may reconnect to an already
            # healthy selected Runtime, but must not enter acquisition (which
            # can create a lock file or start Runtime on a cold installation).
            client_context = AstridClient.open_existing_from_launcher()
        else:
            client_context = AstridClient.open_from_launcher(
                start_pack_host=_product_command_needs_pack_host(family, rest)
            )
        with client_context as client:
            return run_product_family(family, rest, client=client, output_stream=output_stream)
    except Exception as exc:
        from astrid.sdk.exceptions import ServiceUnavailableError

        if not isinstance(exc, ServiceUnavailableError):
            raise
        import sys

        from astrid.core.cli.domain_output import print_result
        from astrid.sdk.contracts import DomainResult

        return print_result(
            DomainResult.failure(exc.to_error_object()),
            as_json="--json" in rest,
            stream=(output_stream if output_stream is not None else sys.stdout) if "--json" in rest else None,
        )


def _product_command_needs_pack_host(family: str, args: list[str]) -> bool:
    """Return the declarative worker-host requirement for one product route.

    The command registry is the dependency source of truth: workspace CRUD
    and reads default to no pack host, while a capability that actually runs
    pack code opts in on its ``CommandSpec``. Unknown routes fail closed until
    argparse can return their normal usage error.
    """
    from astrid.core.cli.domain_product import command_requires_pack_host

    return command_requires_pack_host(family, args)


def _product_top_level_commands() -> frozenset[str]:
    from astrid.core.cli.domain_product import product_top_level_commands

    return product_top_level_commands()


_TOP_LEVEL_HANDLERS = {
    "projects": _dispatch_projects,
    "documents": lambda args: _dispatch_product(["documents", *args]),
    "preferences": lambda args: _dispatch_product(["preferences", *args]),
    "timelines": _dispatch_timelines,
    "media": _dispatch_media,
    "tasks": lambda args: _dispatch_product(["tasks", *args]),
    "runs": lambda args: _dispatch_product(["runs", *args]),
    "generate": _dispatch_generate,
    "dev": lambda args: _dispatch_dev(args),
    "doctor": _dispatch_doctor,
    "backup": _dispatch_backup,
    "skills": _dispatch_skills,
}
_CORE_ROUTE_NAMES = frozenset(_TOP_LEVEL_HANDLERS)

# External packs opt into the CLI through the same declarative registry. This
# keeps pack installation and command exposure separate: a pack is available
# to the runtime without automatically claiming a top-level command.
# Pack ids are discoverable, but never allowed to shadow a core family or an
# outer launcher command. This is a blocklist/precedence rule, not a second
# hand-maintained pack allowlist.
_PACK_ROUTE_BLOCKLIST = frozenset(
    {"agent", "auth", "help", "install", "login", "status", "logout", "revoke", "--help", "--version"}
)
_DYNAMIC_PACK_ROUTE_NAMES: set[str] = set()


def _register_installed_pack_routes() -> None:
    """Register discovered pack ids lazily, preserving core route precedence."""
    from .hivemind import PACK_COMMANDS

    for pack_name in _DYNAMIC_PACK_ROUTE_NAMES:
        _TOP_LEVEL_HANDLERS.pop(pack_name, None)
    _DYNAMIC_PACK_ROUTE_NAMES.clear()
    core_names = _CORE_ROUTE_NAMES
    for pack_name in sorted({spec.pack for spec in PACK_COMMANDS} | _installed_pack_ids()):
        if pack_name in _PACK_ROUTE_BLOCKLIST or pack_name in core_names:
            continue
        _TOP_LEVEL_HANDLERS[pack_name] = (
            lambda args, pack=pack_name: _dispatch_pack(pack, args)
        )
        _DYNAMIC_PACK_ROUTE_NAMES.add(pack_name)


def _clear_dynamic_pack_routes() -> None:
    for pack_name in _DYNAMIC_PACK_ROUTE_NAMES:
        _TOP_LEVEL_HANDLERS.pop(pack_name, None)
    _DYNAMIC_PACK_ROUTE_NAMES.clear()


def compose_profile_handoff(
    manifest_path: str | "Path",
    *,
    support_root: str | "Path",
    registry: "Mapping[str, Any] | None" = None,
    fixtures: "Iterable[Any] | None" = None,
    write: bool = True,
) -> dict[str, Any]:
    """Verify-or-stamp the B-6 handoff at the application composition root.

    This is intentionally separate from transport dispatch.  The generic host
    consumes the resulting stamp, but never discovers profiles or emits it.
    Use ``write=False`` while a resident host may still be reused or refused.
    """

    from astrid.core._shared.boot_manifest import (
        manifest_hash,
        stamp_boot_manifest,
        validate_manifest_path,
    )
    from astrid.core.gateway.boot_conformance import (
        VIBE_PROFILE_REGISTRY,
        vibe_profile_specs,
    )
    validated_manifest_path = validate_manifest_path(
        manifest_path, support_root, require_existing=False
    )

    active_registry = VIBE_PROFILE_REGISTRY if registry is None else registry
    active_fixtures = vibe_profile_specs() if fixtures is None else fixtures
    manifest = stamp_boot_manifest(
        validated_manifest_path,
        support_root=support_root,
        registry=active_registry,
        fixtures=active_fixtures,
        write=write,
    )
    return {
        "path": str(validated_manifest_path),
        "sha256": manifest_hash(manifest),
        "manifest": manifest,
    }


def emit_boot_manifest(
    manifest_path: str | "Path",
    *,
    support_root: str | "Path",
    registry: "Mapping[str, Any] | None" = None,
    fixtures: "Iterable[Any] | None" = None,
) -> dict[str, Any]:
    """Explicit composition-root name for callers that do not need routing."""
    return compose_profile_handoff(
        manifest_path,
        support_root=support_root,
        registry=registry,
        fixtures=fixtures,
    )

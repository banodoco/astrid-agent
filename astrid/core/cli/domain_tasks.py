"""Product tasks family CLI.

This module is the product parser for the ``tasks`` family: ordinary verbs are
**argument parsing plus exactly one SDK call** on the composed
:class:`~astrid.sdk.client.AstridClient` (stamped onto every subparser by
:func:`astrid.core.cli.registration.register_product_commands`), and every
handler renders through the shared product output layer
(:mod:`astrid.core.cli.domain_output`) so the exact five-key JSON envelope,
concise human output, and stable exit codes stay aligned with the frozen SDK
contract.

Verbs (six one-call resource operations plus one durable observer):

- ``create`` — one ``client.tasks.create`` call; accepts ``--project`` (the
  owning project id or immutable slug), ``--capability``, ``--spec`` (a JSON
  object), and the
  optional ``--input-manifest`` (JSON array), generation publication fields,
  plus ``--idempotency-key`` (a fresh key is generated and returned by the SDK
  when absent);
- ``list`` — one ``client.tasks.list`` call (project-scoped read, no key);
- ``show <task_id>`` — one ``client.tasks.show`` call (read, no key);
- ``cancel <task_id>`` — one ``client.tasks.cancel`` call with the same
  idempotency-key contract as create. Operators cooperatively cancel running
  work without exposing the executor-owned attempt fence; an executor may
  provide the complete ``attempt_id``/``lease_id``/``expected_status_version``
  fence through its internal seam, while partial fences remain invalid;
- ``retry <task_id>`` — one ``client.tasks.retry`` call with the same
  idempotency-key contract;
- ``logs <task_id>`` — list task outputs declared with role ``log``, or read
  one managed log object;
- ``events <task_id>`` — one ``client.tasks.events`` call returning the
  task's ordered ``core.task`` stream events (read, no key).
- ``follow <task_id>`` — repeatedly reads ``client.tasks.show`` until the
  task reaches a terminal state or the explicit timeout expires.

Executor lifecycle verbs (``claim``, ``start``, ``heartbeat``) and
plan/step semantics (``plan``, ``step``, ``next``, ``ack``, ``skip``,
``hook``) are **absent by construction**: the parser registers exactly the
six product verbs above, so there is no product parsing path that can reach
them.

This module contains **no SQL**, **no repository logic**, and **no domain
rules**: it parses argv, makes one SDK call, and renders the returned
envelope.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Mapping
from typing import Any

from astrid.core.cli.domain_output import exit_code, print_result
from astrid.core.cli.list_narrow import (
    output_digests,
    output_label_with_short_id,
    resolve_cli_id,
)
from astrid.core.cli.registration import CommandSpec, register_product_commands
from astrid.core.cli.task_progress import (
    follow_summary_record,
    follow_task,
    render_observation_json,
    render_observation_line,
    task_handoff,
)
from astrid.sdk.execution_request import ExecutionRequestError, normalize_execution_request

from astrid.sdk.contracts import DomainResult

__all__ = ["COMMANDS", "build_parser"]

_FAMILY = "tasks"


def _parse_json_object(value: str) -> dict[str, Any]:
    """Parse a JSON object argument (usage error otherwise)."""
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid JSON object: {exc.msg}"
        ) from exc
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError("must be a JSON object")
    return parsed


def _parse_json_array(value: str) -> list[Any]:
    """Parse a JSON array argument (usage error otherwise)."""
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid JSON array: {exc.msg}"
        ) from exc
    if not isinstance(parsed, list):
        raise argparse.ArgumentTypeError("must be a JSON array")
    return parsed

def _parse_execution_request(value: str) -> dict[str, Any]:
    """Parse and normalize one target-aware execution request."""
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"invalid execution request: {exc.msg}") from exc
    try:
        normalized = normalize_execution_request(parsed)
    except ExecutionRequestError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    if normalized is None:
        raise argparse.ArgumentTypeError("execution request must be an object")
    return normalized


def _positive_float(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("must be a finite number greater than zero")
    return parsed


def _add_json_flag(subparser: argparse.ArgumentParser, *, default: bool = False, help_text: str | None = None) -> None:
    subparser.add_argument(
        "--json",
        action="store_true",
        default=default,
        help=help_text or "Print the exact SDK envelope (ok/data/error/receipt/idempotency_key).",
    )


def _add_idempotency_key(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--idempotency-key",
        dest="idempotency_key",
        default=None,
        help="Caller idempotency key (a fresh key is generated when absent).",
    )


def _add_project_arg(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--project",
        default=None,
        help="Owning project id or immutable slug (default: selected project).",
    )


# -- handlers (one SDK call each, no domain rules) -------------------------


def _cmd_create(parsed: argparse.Namespace) -> int:
    kwargs = {
        "project_id": parsed.project,
        "capability": parsed.capability,
        "spec": parsed.spec,
        "input_manifest": parsed.input_manifest,
        "idempotency_key": parsed.idempotency_key,
    }
    if parsed.generation_intent is not None:
        kwargs["generation_intent"] = parsed.generation_intent
    if parsed.settlement_effect is not None:
        kwargs["settlement_effect"] = parsed.settlement_effect
    if parsed.execution_request is not None:
        kwargs["execution_request"] = parsed.execution_request
    result = parsed.client.tasks.create(**kwargs)
    if result.ok and isinstance(result.data, dict):
        data = dict(result.data)
        task_id = str(data.get("task_id") or data.get("id") or "")
        run_id = str(data.get("run_id") or "") or None
        if task_id:
            data.setdefault("task_id", task_id)
            data["handoff"] = task_handoff(
                project=parsed.project,
                task_id=task_id,
                run_id=run_id,
            )
            result = DomainResult.success(
                data,
                receipt=result.receipt,
                idempotency_key=result.idempotency_key,
            )
    if parsed.json or not result.ok:
        return print_result(result, as_json=parsed.json)
    data = result.data
    if isinstance(data, dict) and isinstance(data.get("handoff"), dict):
        print(f"task admitted: {data['task_id']}")
        if data.get("run_id"):
            print(f"run: {data['run_id']}")
        print(f"follow: {data['handoff']['follow']}")
        print(f"inspect: {data['handoff']['inspect']}")
        print(f"events: {data['handoff']['events']}")
        if data["handoff"].get("open"):
            print(f"open: {data['handoff']['open']}")
        print(f"recent: {data['handoff']['recent']}")
        return 0
    return print_result(result)


def _cmd_list(parsed: argparse.Namespace) -> int:
    from astrid.core.cli.list_narrow import all_pages, list_rows, narrow, render_list_table

    # The Runtime pages oldest first, so the newest rows are on the last page: read them all
    # (the first page alone showed a project's oldest work as its "newest").
    result = all_pages(parsed.client.tasks.list, parsed.project)
    narrowed, total = narrow(result, capability=parsed.capability, limit=parsed.limit, as_json=parsed.json)
    if parsed.json:
        return print_result(narrowed, as_json=True)
    return print_result(
        narrowed,
        as_json=False,
        human_renderer=lambda shown: render_list_table(
            list_rows(shown),
            total=total,
            output_of=output_label_with_short_id(_list_universe(parsed, shown)),
            noun="tasks",
        ),
    )


def _list_universe(parsed: argparse.Namespace, shown: Any) -> Any:
    """The project's media digests (one listing read) when a listed task has an output digest to grow."""
    from astrid.core.cli.list_narrow import list_rows
    from astrid.sdk.media_display import project_digests

    return project_digests(parsed.client, parsed.project) if output_digests(list_rows(shown)) else None


def _task_id(parsed: argparse.Namespace) -> tuple[str | None, int | None]:
    """The full task id for a per-id verb (a unique hex prefix is resolved against the project's list)."""
    return resolve_cli_id(parsed.client.tasks.list, parsed.project, parsed.task_id, noun="task", as_json=parsed.json)


def _show_text(parsed: argparse.Namespace, result: Any) -> str:
    """The generic task summary plus its outputs: role, file name, short id, media type, and a log count.

    Short ids grow against the project's media digests (one listing read, only for a task that has
    a real output); if that read fails they print 8 characters."""
    from astrid.core.cli.domain_output import render_human
    from astrid.sdk.media_display import output_media_rows, outputs_section, project_digests, result_outputs

    text = render_human(result)
    if not getattr(result, "ok", False) or not isinstance(result.data, Mapping):
        return text
    rows = result_outputs(result.data)
    shown, _logs = output_media_rows(rows)
    universe = project_digests(parsed.client, parsed.project) if any(r.get("digest") or r.get("object_id") for r in shown) else None
    task_id = result.data.get("task_id") or result.data.get("id") or parsed.task_id
    lines = outputs_section(rows, universe, logs_hint=f"tasks logs {task_id}")
    return "\n".join([text, *lines]) if lines else text


def _cmd_show(parsed: argparse.Namespace) -> int:
    task_id, code = _task_id(parsed)
    if task_id is None:
        return code
    result = parsed.client.tasks.show(task_id)
    code = print_result(result, as_json=parsed.json, human_renderer=lambda shown: _show_text(parsed, shown))
    if result.ok and not parsed.json and isinstance(result.data, Mapping):
        stuck = result.data.get('stuck')
        if isinstance(stuck, Mapping) and isinstance(stuck.get('hint'), str):
            print(stuck['hint'])
    return code


def _cmd_cancel(parsed: argparse.Namespace) -> int:
    task_id, code = _task_id(parsed)
    if task_id is None:
        return code
    result = parsed.client.tasks.cancel(
        task_id,
        idempotency_key=parsed.idempotency_key,
    )
    return print_result(result, as_json=parsed.json)


def _cmd_retry(parsed: argparse.Namespace) -> int:
    task_id, code = _task_id(parsed)
    if task_id is None:
        return code
    result = parsed.client.tasks.retry(
        task_id,
        idempotency_key=parsed.idempotency_key,
    )
    return print_result(result, as_json=parsed.json)


def _cmd_events(parsed: argparse.Namespace) -> int:
    task_id, code = _task_id(parsed)
    if task_id is None:
        return code
    result = parsed.client.tasks.events(task_id)
    return print_result(result, as_json=parsed.json)


def _cmd_logs(parsed: argparse.Namespace) -> int:
    from astrid.core._shared.log_redaction import redact_log

    task_id, code = _task_id(parsed)
    if task_id is None:
        return code
    # The task's terminal result owns its log rows: the host records them there on
    # success and on failure alike, while managed outputs exist only for a success.
    result = parsed.client.tasks.show(task_id)
    if not result.ok:
        return print_result(result, as_json=parsed.json)
    task = result.data if isinstance(result.data, Mapping) else {}
    terminal = task.get("result") if isinstance(task.get("result"), Mapping) else {}
    rows = terminal.get("outputs") if isinstance(terminal.get("outputs"), list) else []
    logs = [row for row in rows if isinstance(row, Mapping) and row.get("role") == "log"]
    if not logs:
        print(redact_log(f"no logs recorded for task {task_id}"), file=sys.stderr)
        return 1
    if parsed.name is not None:
        selected = next(
            (row for row in logs if (row.get("variant_key") or row.get("filename")) == parsed.name),
            None,
        )
        if selected is None:
            print(redact_log(f"no log named {parsed.name} for task {task_id}"), file=sys.stderr)
            return 1
        digest = selected.get("digest") or selected.get("object_id")
        reader = getattr(getattr(parsed.client, "media", None), "read_bytes", None)
        if callable(reader) and digest:
            data = reader(str(digest))
            sys.stdout.buffer.write(redact_log(data.decode("utf-8", errors="replace")).encode("utf-8"))
            return 0
        from astrid.sdk.media_ids import media_id_text

        print(redact_log(f"{selected.get('variant_key') or selected.get('filename')}  {media_id_text(digest) if digest else 'object reference unavailable'}"))
        print("This client cannot read managed output bytes; showing the object reference instead.", file=sys.stderr)
        return 0
    if parsed.json:
        return print_result(DomainResult.success(json.loads(redact_log(json.dumps(logs)))), as_json=True)
    from astrid.sdk.media_ids import media_id_text

    for row in logs:
        name = row.get("variant_key") or row.get("filename") or "-"
        media_type = row.get("media_type") or "-"
        size = row.get("size_bytes", row.get("size", "-"))
        digest = media_id_text(row.get("digest") or row.get("object_id") or "-")
        print(redact_log(f"{name}  {media_type}  {size}  {digest}"))
    return 0


def _follow_kwargs(parsed: argparse.Namespace) -> dict[str, Any]:
    return {"project": parsed.project, "poll_seconds": parsed.poll_seconds, "timeout_seconds": parsed.timeout_seconds}


def _primary_resource(data: Mapping[str, Any]) -> tuple[Mapping[str, Any] | None, str | None]:
    """The first non-log output of a settled follow: its resource row and its location."""
    for output in data.get("outputs") or []:
        if not isinstance(output, Mapping):
            continue
        resource = output.get("resource")
        if isinstance(resource, Mapping) and resource.get("role") == "log":
            continue
        return (resource if isinstance(resource, Mapping) else None), output.get("location")
    return None, None


def _follow_media(data: Mapping[str, Any], universe: Any = None) -> str | None:
    """The short id of the first non-log output (grown within *universe* when given)."""
    from astrid.sdk.media_display import output_short_ids
    from astrid.sdk.media_ids import canonical_digest

    resource, _ = _primary_resource(data)
    if resource is None:
        return None
    digest = canonical_digest(resource.get("digest")) or canonical_digest(resource.get("object_id"))
    return output_short_ids([resource], universe=universe).get(digest) if digest else None


def _completed_line(data: Mapping[str, Any], universe: Any = None) -> str:
    from astrid.sdk.media_ids import canonical_digest

    resource, location = _primary_resource(data)
    label = location or (resource.get("filename") if resource is not None else None) or "-"
    if canonical_digest(label) is not None:  # a bare object id is the digest: show the file name, not 64 hex
        label = (resource.get("filename") if resource is not None else None) or "-"
    line = f"completed task={data.get('task_id') or '-'} run={data.get('run_id') or '-'} output={label}"
    media = _follow_media(data, universe)
    return f"{line} media={media}" if media else line


def _follow_universe(parsed: argparse.Namespace, data: Mapping[str, Any]) -> Any:
    """The project's media digests, read once, only when a finished output has a digest to grow."""
    from astrid.sdk.media_display import project_digests

    return project_digests(parsed.client, parsed.project) if _follow_media(data) else None


def _cmd_follow(parsed: argparse.Namespace) -> int:
    task_id, code = _task_id(parsed)
    if task_id is None:
        return code
    parsed.task_id = task_id
    if parsed.json:
        # JSONL: one observation per line as it happens, then one closing record.
        result = follow_task(
            parsed.client, parsed.task_id, **_follow_kwargs(parsed),
            stream=sys.stdout, render=render_observation_json,
        )
        print(json.dumps(follow_summary_record(result), sort_keys=True, default=str), flush=True)
        return exit_code(result)
    if not sys.stdout.isatty():
        # Piped: one compact line per observation, then one summary line.
        result = follow_task(
            parsed.client, parsed.task_id, **_follow_kwargs(parsed),
            stream=sys.stdout, render=render_observation_line,
        )
        if result.ok and isinstance(result.data, Mapping):
            print(_completed_line(result.data, _follow_universe(parsed, result.data)), flush=True)
            return 0
        return print_result(result)
    print(f"following task {parsed.task_id} in project {parsed.project}")
    result = follow_task(parsed.client, parsed.task_id, **_follow_kwargs(parsed), stream=sys.stdout)
    # Human mode has already shown the successful terminal observation.  A
    # failed terminal state still needs one concise error line.
    if result.ok and isinstance(result.data, dict):
        print("completed")
        outputs = result.data.get("outputs")
        if isinstance(outputs, list) and outputs:
            from astrid.sdk.media_ids import canonical_digest

            for output in outputs:
                if isinstance(output, dict) and output.get("location") and canonical_digest(output["location"]) is None:
                    print(f"output: {output['location']}")
            media = _follow_media(result.data, _follow_universe(parsed, result.data))
            if media:
                print(f"media: {media}")
        elif result.data.get("run_id"):
            print(f"output: available through run {result.data['run_id']}")
        handoff = result.data.get("handoff")
        if isinstance(handoff, dict):
            if handoff.get("open"):
                print(f"open: {handoff['open']}")
            print(f"inspect: {handoff['inspect']}")
            print(f"events: {handoff['events']}")
            print(f"recent: {handoff['recent']}")
        return 0
    return print_result(result)


# -- parser ----------------------------------------------------------------


def _configure_create(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument(
        "--capability", required=True, help="Capability id this task invokes."
    )
    subparser.add_argument(
        "--spec",
        type=_parse_json_object,
        required=True,
        help="Immutable task spec as a JSON object (e.g. '{\"size\": 1}').",
    )
    subparser.add_argument(
        "--input-manifest",
        dest="input_manifest",
        type=_parse_json_array,
        default=None,
        help="Optional input manifest as a JSON array.",
    )
    subparser.add_argument(
        "--generation-intent",
        dest="generation_intent",
        type=_parse_json_object,
        default=None,
        help=(
            "Optional generation publication declaration JSON. The runtime "
            "validates it and associates settled outputs with a Generation."
        ),
    )
    subparser.add_argument(
        "--settlement-effect",
        dest="settlement_effect",
        type=_parse_json_object,
        default=None,
        help=(
            "Optional generic settlement effect JSON. Pair this with "
            "--generation-intent when using the raw task admission path."
        ),
    )
    subparser.add_argument(
        "--execution-request",
        dest="execution_request",
        type=_parse_execution_request,
        default=None,
        help=(
            "Target-aware execution request JSON. The target must be exactly "
            "one of default, profile, machine, or runpod."
        ),
    )
    _add_idempotency_key(subparser)
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_create)


def _configure_list(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument("--capability", default=None, metavar="ID",
                           help="Only tasks of this capability (e.g. rendering.render; a prefix like pixel. works too).")
    subparser.add_argument("--limit", type=int, default=None,
                           help="The newest N (default 50 for the human view, everything with --json; 0 = everything).")
    _add_json_flag(
        subparser,
        default=False,
        help_text="Print the exact SDK envelope with every row and full spec. Default: a short table.",
    )
    subparser.set_defaults(handler=_cmd_list)


def _configure_show(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument("task_id", help="Task id, or a unique hex prefix of at least 8 characters.")
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_show)


def _configure_cancel(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument("task_id", help="Task id, or a unique hex prefix of at least 8 characters.")
    _add_idempotency_key(subparser)
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_cancel)


def _configure_retry(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument("task_id", help="Task id, or a unique hex prefix of at least 8 characters.")
    _add_idempotency_key(subparser)
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_retry)


def _configure_events(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument("task_id", help="Task id, or a unique hex prefix of at least 8 characters.")
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_events)


def _configure_logs(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument("task_id", help="Task id, or a unique hex prefix of at least 8 characters.")
    subparser.add_argument("--name", default=None, help="Print one named log's bytes.")
    _add_json_flag(subparser, help_text="Print only role=log managed-output rows as a JSON envelope.")
    subparser.set_defaults(handler=_cmd_logs)


def _configure_follow(subparser: argparse.ArgumentParser) -> None:
    _add_project_arg(subparser)
    subparser.add_argument("task_id", help="Task id, or a unique hex prefix of at least 8 characters.")
    subparser.add_argument(
        "--poll-seconds",
        type=_positive_float,
        default=2.0,
        help="Runtime task-read interval in seconds (default: 2).",
    )
    subparser.add_argument(
        "--timeout-seconds",
        type=_positive_float,
        default=3600.0,
        help="Stop following after this many seconds (default: 3600).",
    )
    _add_json_flag(
        subparser,
        default=False,
        help_text="One JSON object per line (JSONL): each observation, then a final record. "
        "Default: one progress line per observation (a fuller view on a terminal).",
    )
    subparser.set_defaults(handler=_cmd_follow)


COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec(
        "create",
        help="Admit one immutable task "
        "(one SDK call; idempotency key and receipt returned).",
        configure=_configure_create,
    ),
    CommandSpec(
        "list",
        help="List every task in a project (created_at then id).",
        configure=_configure_list,
    ),
    CommandSpec(
        "show",
        help="Show one task's full immutable read model by id.",
        configure=_configure_show,
    ),
    CommandSpec(
        "cancel",
        help="Cancel one nonterminal task (running work is cooperatively fenced).",
        configure=_configure_cancel,
    ),
    CommandSpec(
        "retry",
        help="Retry one eligible failed/expired task (one SDK call).",
        configure=_configure_retry,
    ),
    CommandSpec(
        "events",
        help="Show one task's ordered core.task stream events.",
        configure=_configure_events,
    ),
    CommandSpec(
        "follow",
        help="Follow durable task state to completion with quiet progress updates.",
        configure=_configure_follow,
    ),
    CommandSpec(
        "logs",
        help="List or read one task's managed log outputs.",
        configure=_configure_logs,
    ),
)


class _TasksParser(argparse.ArgumentParser):
    def parse_args(self, args: Any = None, namespace: Any = None) -> argparse.Namespace:
        parsed = super().parse_args(args, namespace)
        if not parsed.project:
            from astrid.core.cli.current_project import resolve_current_project

            parsed.project = resolve_current_project(parsed)
            if not parsed.project:
                self.error("no project selected; run astrid projects select <id> or pass --project")
        return parsed


def build_parser(client: Any) -> argparse.ArgumentParser:
    """Build the ``tasks`` product-family parser stamped with *client*.

    Exactly the eight product verbs above are registered; executor lifecycle
    and plan/step verbs are absent by construction.
    """
    parser = _TasksParser(
        prog="astrid tasks",
        description=(
            "Task create/list/show/cancel/retry/events/follow/logs (product family); "
            "executor lifecycle verbs are not exposed."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    register_product_commands(
        subparsers, COMMANDS, family=_FAMILY, client=client
    )
    return parser

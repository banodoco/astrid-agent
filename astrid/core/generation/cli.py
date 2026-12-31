"""Thin public CLI for the existing generation SDK facade."""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import os
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from astrid.core.generation import cli_shared

_logger = logging.getLogger(__name__)
_generation_output: ContextVar[Any] = ContextVar('astrid_generation_cli_output', default=None)
_dispatch_marks: ContextVar[list[tuple[float, float] | None] | None] = ContextVar(
    'astrid_generation_dispatch_marks', default=None
)


@contextlib.contextmanager
def dispatch_timing(marks: tuple[float, float]):
    """Carry gateway timing across the one-argument CLI entry point."""
    # Copied contexts share this lease, so exiting the owner invalidates even
    # copies that outlive the command. Nested scopes retain separate leases.
    lease: list[tuple[float, float] | None] = [marks]
    token = _dispatch_marks.set(lease)
    try:
        yield
    finally:
        lease[0] = None
        _dispatch_marks.reset(token)

# One table of what each generation kind needs at the CLI boundary: its help
# noun, the SDK keyword that carries its dimensions, whether a video prompt
# alone is refused, and (audio only) its modes.
_KIND_SPEC: dict[str, dict[str, Any]] = {
    'image': {'noun': 'an image', 'dimension_key': 'size'},
    'video': {'noun': 'a video', 'dimension_key': 'resolution', 'prompt_only_guard': True},
    # audio_modes: the sound-generating modes (music, tts, sfx); the table contract tests pin this tuple.
    # transcribe_modes: modes that take --audio-ref and yield a transcript, not sound. Kept under its own
    # key so audio_modes stays unchanged. workflow_modes are explicitly saved raw audio graphs.
    'audio': {'noun': 'audio', 'dimension_key': 'resolution', 'audio_modes': ('music', 'tts', 'sfx'),
              'transcribe_modes': ('transcribe',), 'workflow_modes': ('workflow',)},
}


def _generate_facade() -> Any:
    """Load the SDK facade directly, avoiding astrid package lazy exports."""
    from astrid.sdk.generation import generate

    return generate


def _open_client() -> Any:
    """Acquire the Runtime connection at the explicit public CLI boundary."""
    from astrid.sdk.client import AstridClient
    from astrid.sdk.command_timing import stage

    with stage("Runtime connection"):
        return AstridClient.open_from_launcher()


def _no_generation_target(target: str, *, repo=None, client=None) -> bool:
    """Whether a local request has no engine and no ComfyUI to run on.

    Read-only: it never starts a recorded engine (it stops at the install
    record) and only probes an unbound discovery address, as the facade does.
    Anything it cannot settle is left to the facade's normal path.
    """
    try:
        from astrid.core.generation import placement as placements
        from astrid.core.generation.engine_local_endpoint import recorded_engine_root
        from astrid.core.generation.preflight import _select_generation_target

        if recorded_engine_root('comfyui') is not None:
            return False
        # Same inputs as the facade's own decision: the request, the repo and the client it would get.
        placement = placements.resolve_placement(placements.request_from_selector(target), repo=repo, client=client)
        return _select_generation_target(placements.comfy_selector(placement), repo=repo) is None
    except Exception:  # noqa: BLE001 - an unavailable target probe must leave admission to its owner.
        _logger.debug("Could not settle whether a local generation target is available", exc_info=True)
        return False


class _TimingAction(argparse._HelpAction):
    """A CLI-only store-true option omitted by parser-derived tool schemas."""

    def __init__(self, option_strings, dest, default=False, required=False, help=None):
        argparse.Action.__init__(self, option_strings, dest, nargs=0, const=True,
                                 default=default, required=required, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        setattr(namespace, self.dest, self.const)


class _Once(argparse.Action):
    """Reject repeated convenience flags instead of silently keeping the last."""

    def __call__(self, parser, namespace, value, option_string=None):
        seen = vars(namespace).setdefault('_supplied_once', set())
        if self.dest in seen:
            raise argparse.ArgumentError(self, "specified more than once")
        seen.add(self.dest)
        setattr(namespace, self.dest, value)


class _NonEmptyRef(_Once):
    """Reject an empty reference before it reaches the SDK's resolvers."""

    def __call__(self, parser, namespace, value, option_string=None):
        if not str(value).strip():
            parser.error(f"{option_string} needs a non-empty file path or media id")
        super().__call__(parser, namespace, value, option_string)


# The boundary B report link is a help-only detail. The requirements subparser
# carries this placeholder and resolves it while rendering, so building the
# parser — and the gateway's own census of its subcommands — never imports the
# admission stack (Plan 54 SP-17).
_REPORT_LINK = '__ASTRID_REPORT_LINK__'


class _GenerationParser(argparse.ArgumentParser):
    json_errors = False
    requirements_errors = False

    def format_help(self) -> str:
        text = super().format_help()
        if _REPORT_LINK in text:
            from astrid.core.generation.requirements_admission import BETA_ISSUE_URL
            text = text.replace(_REPORT_LINK, BETA_ISSUE_URL)
        return text

    def error(self, message):
        if self.requirements_errors:
            # Parser errors can include raw argument values. The public preview
            # boundary must never echo an unadmitted credential or path.
            from astrid.core.generation.preflight import generation_error
            raise generation_error(ValueError('Invalid requirements preview arguments; use a JSON FILE and read-only options.'),
                                   code='input_rejected') from None
        from astrid.sdk.generation import _CLAIM_CONTROLS
        flags = {'--' + name.replace('_', '-') for name in _CLAIM_CONTROLS}
        flags.update({'--capacity-timeout', '--no-wait-for-capacity'})
        if any(flag in message for flag in flags) or ('--consent' in message and "'paid'" in message):
            message += '; use `astrid machines claim` for machine rental choices'
        if self.json_errors:
            from astrid.core.generation.preflight import generation_error
            raise generation_error(ValueError(message), code='input_rejected', details={'constraint': message})
        super().error(message)


def _common_options(command):
    from .consent import consent_scope
    command.add_argument('--input', action='append', default=[], metavar='NAME=VALUE',
                         help='Set a declared input; Codex image supports prompt_mode=agent|verbatim.')
    command.add_argument('--engine', action=_Once)
    command.add_argument('--no-wait', action='store_true', help='Return the admitted task; follow it separately.')
    command.add_argument('--consent', action='append', type=consent_scope, metavar='{user_env,code}', default=[],
                         help='Use code=TOKEN only after showing the exact code warning to the person.')
    command.add_argument('--recovery-path', action=_Once, help='Save the exact Runtime admission receipt.')


def _validate_datacenter(placement, datacenter, parser):
    """Validate the datacenter for a claim quote."""
    from astrid.core.generation.placement import is_runpod_placement

    if datacenter is None:
        return
    if not is_runpod_placement(placement):
        parser.error("--datacenter requires --placement runpod")
    if not datacenter.strip():
        parser.error("--datacenter must be a nonempty datacenter ID")


def _entry_help(description: dict[str, Any]) -> str:
    lines = [f"Entry: {description['id']} ({description['source']}, {description['kind']})",
             "Modes: " + ", ".join(description["modes"])]
    if description.get("license_notice"):
        lines.append(description["license_notice"])
    if description.get("source") == "grouped":
        lines.append("Owner: " + ", ".join(description.get("owners") or [description.get("pack")]))
        for item in description["implementations"]:
            marker = "*" if item["selected"] else " "
            lines.append(f" {marker} {description['id']}@{item['id']}  {item['entry']}  engine={item['engine']}"
                         f"  {item['availability']}" + (f": {item['reason']}" if item.get("reason") else ""))
        problem = description.get("selection_error")
        if problem:
            lines.append(f"Selection: {problem['message']}")
            if problem.get("fix"):
                lines.append(f"  fix: {problem['fix']}")
    selected = description.get("mode")
    schemas = {selected: description} if selected else description.get("mode_descriptions", {})
    for mode, schema in schemas.items():
        lines.append(f"Inputs for mode {mode}:")
        for field in schema.get("inputs", []):
            status = "required" if field.get("required") else "optional"
            if "default" in field:
                status += ", default=" + json.dumps(field["default"], sort_keys=True)
            lines.append(f"  {field['name']} ({field['type']}; {status})")
            if field.get("description"):
                lines.append("    " + field["description"])
            if field.get("aliases"):
                lines.append("    Aliases: " + ", ".join(field["aliases"]))
            for key in ("choices", "min", "max", "range"):
                if key in field:
                    lines.append(f"    {key}: " + json.dumps(field[key], sort_keys=True))
    return "\n".join(lines)


def _intent_groups(description: dict[str, Any]) -> str:
    """Render the entry's authored intent index without interpreting its kinds."""
    lines = []
    for group in description.get('intent_index', []):
        lines.append(group['intent'])
        for contribution in group['contributions']:
            lines.append(f"  {contribution['id']}: {contribution['skill_section']}")
            lines.append(f"    Choose when: {contribution['choose_when']}")
            lines.append(f"    Gives up: {contribution['gives_up']}")
            if 'library' in contribution:
                lines.append(f"    Library: {json.dumps(contribution['library'], sort_keys=True, ensure_ascii=False)}")
        lines.append('')
    return '\n'.join(lines).rstrip() or 'No intent sections declared.'


def _context_description(argv: list[str]) -> dict[str, Any] | None:
    if not argv or argv[0] not in {"image", "video", "audio"} or not any(
            item in {"-h", "--help"} for item in argv):
        return None
    selector = argparse.ArgumentParser(add_help=False)
    selector.add_argument("--entry")
    selector.add_argument("--model")
    selector.add_argument("--mode")
    parsed, _ = selector.parse_known_args(argv[1:])
    entry_id = parsed.entry or parsed.model
    if entry_id is None:
        return None
    if parsed.entry and parsed.model and parsed.entry != parsed.model:
        selector.error("--model and --entry select different generation entries")
    from astrid.core.generation.entries import describe_entry
    try:
        description = describe_entry(entry_id, mode=parsed.mode)
    except (ValueError, KeyError) as exc:
        selector.error(str(exc))
    if description["kind"] != argv[0]:
        selector.error(f"entry {entry_id!r} does not support {argv[0]}")
    return description


def _attached_workflow_endpoint(parsed: argparse.Namespace) -> str:
    """The attached ComfyUI endpoint for ``describe FILE --placement URL``; empty when not that form."""
    if not (parsed.placement and '://' in parsed.placement and parsed.workflow and parsed.entry is None):
        return ''
    if not Path(parsed.workflow).expanduser().exists():
        return ''
    from astrid.core.generation import placement as placements
    from astrid.core.generation import settings, targets
    endpoint = placements.resolve_placement(placements.request_from_selector(parsed.placement)).endpoint or ''
    try:  # loopback only, like `settings set placement`: nothing is sent to any other host
        return targets.normalize_target({'endpoint': endpoint}).endpoint
    except (targets.TargetConfigError, ValueError) as exc:
        raise ValueError(settings.ATTACHED_REFUSAL) from exc


def _grouped_request(parsed: argparse.Namespace, values: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve ``--entry TOOL[@IMPLEMENTATION]`` once, before any Runtime or provider is touched.

    Returns the description the request continues with and the selection, which carries the
    inputs renamed to the implementation's own ports. The tool's values go to the SDK unchanged:
    it binds them by the same selection.
    """
    from astrid.core.generation import settings
    from astrid.core.generation.entries import select_grouped, validate_grouped_inputs

    pins = settings.read_snapshot(None).content.get('defaults', {})
    selection = select_grouped(parsed.entry, kind=parsed.modality, mode=parsed.mode,
                               engine=getattr(parsed, 'engine', None), pins=pins)
    inputs = validate_grouped_inputs(selection, values)
    return ({'id': selection['tool'], 'kind': selection['kind'], 'source': 'grouped',
             'mode': selection['mode']}, {**selection, 'inputs': inputs})


def _json_inputs(path: str) -> dict[str, Any]:
    def object_pairs(pairs):
        values = {}
        for name, value in pairs:
            if name in values:
                raise ValueError(f"duplicate JSON input {name!r}")
            values[name] = value
        return values

    def invalid_constant(value):
        raise ValueError(f"invalid JSON constant {value}")

    # JSON is UTF-8 by definition; never the Windows ANSI code page. utf-8-sig tolerates a BOM.
    values = json.loads(Path(path).expanduser().read_text(encoding="utf-8-sig"), object_pairs_hook=object_pairs,
                        parse_constant=invalid_constant)
    if not isinstance(values, dict):
        raise ValueError("--inputs-json must contain a JSON object")
    return values


def _parser(
    contextual: dict[str, Any] | None = None, *, include_requirements: bool = False
) -> _GenerationParser:
    parser = _GenerationParser(
        prog="astrid generate",
        description="Generate media through the selected Comfy target and the Astrid runtime.",
    )
    sub = parser.add_subparsers(dest="modality", required=True)
    command = sub.add_parser('list', help='List generation entries and readiness.')
    command.add_argument('--kind', choices=('image', 'video', 'audio', 'generation', 'fixture'))
    command.add_argument('--json', action='store_true')
    templates = sub.add_parser('templates', help='List and inspect generation request templates.')
    template_sub = templates.add_subparsers(dest='template_command', required=True)
    template_sub.add_parser('list', help='List installed templates.')
    show = template_sub.add_parser('show', help='Show a template and its holes.')
    show.add_argument('name')
    for name in ("image", "video", "audio"):
        modality = name
        spec = _KIND_SPEC[modality]
        command = sub.add_parser(name, help=f"Generate {spec['noun']}.",
            epilog=_entry_help(contextual) if contextual and contextual["kind"] == modality else None,
            formatter_class=argparse.RawDescriptionHelpFormatter)
        command.set_defaults(modality=modality)
        command.add_argument("prompt", nargs="?", help="Describe the media to generate.")
        command.add_argument('--prompt', dest='named_prompt', action=_Once)
        command.add_argument("--model", action=_Once, help="Generation catalog entry ID (legacy selector).")
        command.add_argument("--entry", action=_Once, help="Generation entry ID; use --help to inspect its declared inputs.")
        command.add_argument("--inputs-json", action=_Once, metavar="FILE", help="Read declared entry inputs from a JSON object.")
        if modality == 'video':
            command.add_argument('--template', action=_Once)
            command.add_argument('--set', action='append', default=[], metavar='HOLE=JSON')
            command.add_argument('--from-shot', action=_Once, metavar='SHOT')
            command.add_argument('--timeline', action=_Once)
            command.add_argument('--write', action=_Once, metavar='FILE')
        command.add_argument("--mode", action=_Once,
                             choices=(spec.get('audio_modes', ()) + spec.get('transcribe_modes', ()) + spec.get('workflow_modes', ())) or None,
                             required='audio_modes' in spec, help=("Audio mode: music, tts, or sfx. Use transcribe with --audio-ref FILE for word timings; workflow with --entry NAME for a saved raw audio graph." if 'audio_modes' in spec
                             else "Generation mode; inferred from the supplied inputs by default."))
        command.add_argument("--execution", action=_Once, help="Catalog execution backend, when explicitly selected.")
        command.add_argument(
            "--placement", action=_Once, default='auto', metavar="PLACEMENT",
            help="auto (default), managed, a loopback ComfyUI URL, runpod or modal.",
        )
        command.add_argument("--approval-ref", action=_Once, metavar="DIGEST",
                             help="Host-issued approval digest for one paid per-call machine call; "
                                  "requires an explicit --placement machine kind.")
        command.add_argument("--max-lifetime", action=_Once, type=float, metavar="SECONDS",
                             help="Bound one paid call's lifetime in seconds. Default: the machine's own bound.")
        command.add_argument("--project", help="Project ID or slug; otherwise use the selected project.")
        command.add_argument("--out", help="Caller-local output file or directory (default: ./outputs/<task-id>/).")
        command.add_argument("--dry-run", action="store_true", help="Show the generation plan without running it.")
        # ``generate video`` already spells ``--timeline`` for a request template.
        _destination_options(command, timeline=modality != 'video')
        command.add_argument("--edit", "--image-ref", dest="image_ref", action=_NonEmptyRef, help="Reference image for an edit or image-to-video request.")
        if modality == "image":
            command.add_argument("--ref", action="append", default=[], metavar="DIGEST_OR_PATH",
                                 help='Additional ordered Codex reference; optionally quote as "PATH role=TEXT".')
        if modality in {'video', 'audio'}:
            command.add_argument('--video-ref', action=_Once, metavar='FILE', help='Reference video for video generation or Foley sound effects.')
        if modality == 'audio':
            command.add_argument('--audio-ref', action=_Once, metavar='FILE_OR_MEDIA',
                                 help='Audio or video to transcribe, or the saved workflow\'s one audio input: a local file, or a project media id or digest (needs --project).')
        command.add_argument("--width", action=_Once, type=int)
        command.add_argument("--height", action=_Once, type=int)
        command.add_argument("--steps", action=_Once, type=int)
        command.add_argument("--seed", action=_Once, type=int)
        command.add_argument("--cfg", "--guidance-scale", dest="guidance_scale", action=_Once, type=float)
        command.add_argument("--negative-prompt", action=_Once)
        command.add_argument("--frames", action=_Once, type=int)
        command.add_argument("--fps", action=_Once, type=float)
        command.add_argument("--align", action=_Once, choices=("align", "check", "trust"),
                             help="align: fetch what the target lacks; "
                                  "check: judge models against the target's inventory, fetch nothing (local default); "
                                  "trust: accept the workflow's declared models as present on the target, unverified.")
        command.add_argument("--json", action="store_true", help="Print the SDK result as JSON.")
        command.add_argument("--timings", action=_TimingAction, help="Print command stage timings.")
        _common_options(command)
        if 'audio_modes' in spec:
            command.add_argument('--resume', action='store_true', help='Resume from the admission receipt.')
    command = sub.add_parser("describe", help="Describe an entry or quote a machine; rent with astrid machines claim.")
    command.add_argument('workflow', nargs='?')
    command.add_argument("--entry")
    command.add_argument("--mode")
    command.add_argument('--intent', action='store_true', help='Index the entry\'s authored skill sections by intent.')
    command.add_argument('--placement', action=_Once, help='Describe the retained RunPod target.')
    command.add_argument('--engine', action=_Once, default='comfyui')
    command.add_argument("--gpu", action="append", metavar="GPU_TYPE",
                         help="RunPod GPU type to quote for astrid machines claim; repeat in preference order.")
    command.add_argument("--datacenter", action=_Once, metavar="ID",
                         help="RunPod datacenter to quote for astrid machines claim.")
    command.add_argument('--max-hourly-usd', action=_Once, type=float,
                         help='Disclose a waiting-policy hourly ceiling even when the GPU is out of stock.')
    command.add_argument("--json", action="store_true")
    command = sub.add_parser("workflow", help="Run an unregistered VibeComfy bundle or UI workflow.")
    command.add_argument("workflow", help="Canonical bundle directory, workflow.py, or UI JSON.")
    command.add_argument("--as-entry", action=_Once, help="Save the workflow as an entry before running it.")
    command.add_argument('--replace', action='store_true')
    command.add_argument('--no-run', action='store_true',
                         help='With --as-entry: save the entry and queue nothing on any target.')
    command.add_argument('--inputs-json', action=_Once, metavar='FILE')
    command.add_argument("--placement", action=_Once, default="auto")
    command.add_argument("--approval-ref", action=_Once, metavar="DIGEST",
                         help="Host-issued approval digest for one paid per-call machine call; "
                              "requires an explicit --placement machine kind.")
    command.add_argument("--max-lifetime", action=_Once, type=float, metavar="SECONDS",
                         help="Bound one paid call's lifetime in seconds. Default: the machine's own bound.")
    command.add_argument("--mode", action=_Once, help="Workflow mode, when it cannot be inferred.")
    command.add_argument("--project")
    command.add_argument("--out")
    command.add_argument("--prompt", action=_Once)
    command.add_argument("--negative-prompt", action=_Once)
    command.add_argument("--edit", "--image-ref", dest="image_ref", action=_NonEmptyRef)
    command.add_argument("--width", action=_Once, type=int)
    command.add_argument("--height", action=_Once, type=int)
    command.add_argument("--seed", action=_Once, type=int)
    command.add_argument("--frames", action=_Once, type=int)
    command.add_argument("--fps", action=_Once, type=float)
    command.add_argument("--steps", action=_Once, type=int)
    command.add_argument("--cfg", '--guidance-scale', dest="guidance_scale", action=_Once, type=float)
    command.add_argument("--dry-run", action="store_true")
    _destination_options(command)
    command.add_argument("--json", action="store_true")
    command.add_argument("--timings", action=_TimingAction, help="Print command stage timings.")
    _common_options(command)
    command = sub.add_parser(
        "script",
        help="Run an isolated ad-hoc generation script through a brokered provider.",
    )
    command.add_argument(
        "script",
        help="Path to a Python script defining generate(job, post, out), or '-' to read from stdin.",
    )
    command.add_argument("--project", action=_Once, help="Target Astrid project slug or ID.")
    command.add_argument("--provider", action=_Once, default="vertex", help="Approved provider backend (default: vertex).")
    command.add_argument("--model", action=_Once, required=True, help="Provider model identifier.")
    command.add_argument("--prompt", action=_Once, default="", help="Prompt text exposed in job['prompt'].")
    command.add_argument("--params", action=_Once, help="JSON object string or @file path exposed in job['params'].")
    command.add_argument("--max-calls", action=_Once, type=int, default=1, help="Maximum approved post() calls (default: 1).")
    command.add_argument("--placement", action=_Once, default="machine", help="Execution placement (default: machine).")
    command.add_argument("--approval-ref", action=_Once, metavar="DIGEST", help="Host-issued PaidCallApproval SHA-256 digest.")
    command.add_argument("--location", action=_Once, help="Provider region/location (default: global for vertex).")
    command.add_argument("--vertex-project", action=_Once, help="Google Cloud project ID override for Vertex.")
    command.add_argument("--out", action=_Once, help="Optional output directory.")
    command.add_argument("--dry-run", action="store_true", help="Preview script digest, consent token, and settlement effect without executing.")
    _destination_options(command)
    command.add_argument("--json", action="store_true", help="Print JSON output.")
    command.add_argument("--timings", action=_TimingAction, default=None, help=argparse.SUPPRESS)
    _common_options(command)
    command = sub.add_parser('land', help='Place a settled generation on a timeline; retry only the timeline step.',
                             description='Run only the timeline step of a settled `generate` call whose '
                                         'destination could not place the result, once. Running it again '
                                         'adds no second clip.')
    command.add_argument('task_id', help='Task id of the settled generation.')
    command.add_argument('--timeline', required=True, help='Timeline to place the result on.')
    command.add_argument('--track', required=True, help='Track on that timeline.')
    command.add_argument('--at', dest='at', required=True, type=_at_value, metavar='SECONDS|end',
                         help="Start time on the track, or 'end' for the end of that track.")
    command.add_argument('--for', dest='for_seconds', action=_Once, type=float, metavar='SECONDS',
                         help='Length of the placed clip in seconds.')
    command.add_argument('--json', action='store_true')
    command = sub.add_parser('align', help='Inspect locked managed assets; apply with explicit user_env consent.')
    selection = command.add_mutually_exclusive_group()
    selection.add_argument('--entry', action=_Once, metavar='ID')
    selection.add_argument('--all', action='store_true')
    command.add_argument('--apply', action='store_true')
    from .consent import consent_scope
    command.add_argument('--consent', action='append', type=consent_scope, metavar='{user_env,code}', default=[])
    command.add_argument('--json', action='store_true')
    if include_requirements:
        # Raw epilog: the report link must reach the reader unbroken. It is the
        # one boundary B label's report link (RS1.5 boundary_status), resolved
        # when this help renders rather than when a request is parsed.
        command = sub.add_parser('requirements', help='Preview the exact requirements of a JSON workflow file '
                                 '(read-only), or apply an approved plan with --apply DIGEST.',
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog='Apply imports FILE into the saved entry named by --entry NAME and\n'
                                        'records its action record and lock there (an ENTRY-only form is not\n'
                                        'supported). It needs a one-time custody enrollment first:\n'
                                        '  astrid generate requirements-enroll\n'
                                        'A failed, restarted or interrupted apply continues with --resume;\n'
                                        'a retry is never a new start.\n'
                                        'On macOS and Windows apply is a beta: the approval protection is not '
                                        'yet proven there.\nReport problems at ' + _REPORT_LINK)
        command.add_argument('source', metavar='FILE', help='JSON workflow file (ENTRY and Python are not supported).')
        command.add_argument('--placement', action=_Once, default='auto')
        command.add_argument('--add', action='append', default=[], metavar='URL[@REF]')
        command.add_argument('--add-model', action='append', default=[], metavar='DEST=URL#sha256')
        command.add_argument('--consent', action='append', type=consent_scope, metavar='{user_env,code}', default=[],
                             help='user_env, or --consent code=CODE from the plan to approve node code outside '
                                  'the catalog or baked pins.')
        command.add_argument('--apply', action=_Once, metavar='DIGEST',
                             help='Install exactly the approved plan with this digest. Code outside the catalog '
                                  'or baked pins also needs --consent code=CODE. Needs --entry NAME. Beta on '
                                  'macOS and Windows (see below).')
        command.add_argument('--entry', action=_Once, metavar='NAME',
                             help='With --apply: the saved entry that receives FILE, the action record and '
                                  'the lock.')
        intent = command.add_mutually_exclusive_group()
        intent.add_argument('--resume', action='store_true',
                            help='With --apply: continue the recorded operation for DIGEST after a failure, '
                                 'restart or interruption; only remaining actions run.')
        intent.add_argument('--inspect', action='store_true',
                            help='With --apply: show the recorded operation for DIGEST (read-only).')
        command.add_argument('--recover', action='store_true',
                             help='With --apply --resume: recover an interrupted download or acknowledge a '
                                  'publication only from independently verified evidence.')
        command.add_argument('--dry-run', action='store_true', help='Preview only (also the default).')
        command.add_argument('--json', action='store_true', help='Print the exact plan as JSON (also the default).')
        command = sub.add_parser('requirements-enroll',
                                 help='Enroll the one-time custody home that requirements --apply needs.',
                                 description='Create the owner-only custody home and witness that '
                                             '`generate requirements --apply` records its operations in, for the '
                                             'Runtime realm and actor of this verified session. Apply never '
                                             'enrolls on its own. These files keep other users out; they do not '
                                             'protect against other programs running as you.')
        command.add_argument('--reenroll', action='store_true',
                             help='After an Astrid or VibeComfy upgrade: enroll a new custody home. Operations '
                                  'in the old home are not carried forward.')
        command.add_argument('--json', action='store_true', help='Print the result as JSON (also the default).')
    command = sub.add_parser('fetch-models', help='Show, then download on confirmation, the models an entry lacks on your own ComfyUI.')
    command.add_argument('entry')
    command.add_argument('mode')
    command.add_argument('--comfy-url', required=True)
    command.add_argument('--apply', metavar='PLAN_SHA256', help='Download exactly the plan with this digest.')
    command.add_argument('--json', action='store_true')
    # The portable installer's package and its file-lock dependency are heavy
    # and are only needed by the command itself, so its user-local default is
    # resolved at dispatch, not while building the parser the help path renders
    # (Plan 54 SP-27).
    command = sub.add_parser('install-comfyui', help='Show, then on confirmation set up, a separate ComfyUI Portable install on this computer.',
                             description='Set up a separate ComfyUI Portable install on this computer at no cost.')
    command.add_argument('--destination', type=Path, default=None)
    action = command.add_mutually_exclusive_group()
    action.add_argument('--apply', metavar='OFFER_SHA256', help='Install exactly the offer with this digest.')
    action.add_argument('--restore', metavar='ATTACHMENT_SHA256',
                        help='Restore the previous target and placement from the saved attachment.')
    command.add_argument('--json', action='store_true')
    command = sub.add_parser('targets', help='Inspect or explicitly save the selected Comfy target.')
    command.add_argument('--placement', action=_Once, default='auto')
    command.add_argument('--engine', action=_Once, default='comfyui')
    command.add_argument('--save', action='store_true')
    command.add_argument('--input', action='append', default=[])
    command.add_argument('--through', action=_Once, choices=('compatible', 'computes'), default='compatible')
    command.add_argument('--compute-device', action=_Once, metavar='DEVICE')
    command.add_argument('--compute-backend', action=_Once, choices=('cuda', 'mps'), default='cuda')
    command.add_argument('--required-operation', action='append', default=None,
                         help='Exact required operator/dtype pair for the selected environment.')
    command.add_argument('--json', action='store_true')
    command = sub.add_parser('launch', help='Launch or re-probe only the selected human ComfyUI.')
    command.add_argument('--placement', action=_Once, default='auto')
    command.add_argument('--engine', action=_Once, default='comfyui')
    command.add_argument('--consent', action='append', choices=('user_env',), default=[])
    command.add_argument('--timeout', action=_Once, type=float, default=10.0,
                         help='Launch and health deadline in seconds (positive, at most 30).')
    command.add_argument('--json', action='store_true')
    command = sub.add_parser('defaults', help='List, pin (set) or unpin (unset) the default entry of each kind/mode slot.')
    command.add_argument('--json', action='store_true')
    actions = command.add_subparsers(dest='defaults_action')
    pin = actions.add_parser('set', help='Pin an entry as the default for a slot.')
    pin.add_argument('kind', choices=('image', 'video', 'audio'))
    pin.add_argument('mode')
    pin.add_argument('entry')
    pin.add_argument('--pack', help='Pack id, when several packs offer the entry.')
    pin.add_argument('--json', action='store_true')
    unpin = actions.add_parser('unset', help='Remove the pin for a slot.')
    unpin.add_argument('kind', choices=('image', 'video', 'audio'))
    unpin.add_argument('mode')
    unpin.add_argument('--json', action='store_true')
    command = sub.add_parser('scan', help='List the running loopback ComfyUI servers (read-only).')
    command.add_argument('--ports', default='8188,8000', help='Comma-separated loopback ports to probe.')
    command.add_argument('--json', action='store_true', help='Print JSON (the default; kept for symmetry).')
    command = sub.add_parser('settings', help='Edit the generation settings document as a file.')
    actions = command.add_subparsers(dest='settings_action', required=True)
    out = actions.add_parser('checkout', help='Write the settings document to a new file.')
    out.add_argument('--file', required=True)
    back = actions.add_parser('checkin', help='Save an edited checkout; a stale one is refused.')
    back.add_argument('file')
    one = actions.add_parser('set', help='Save one setting; placement takes a ComfyUI URL.')
    one.add_argument('key', choices=('placement',))
    one.add_argument('value')
    gone = actions.add_parser('unset', help='Remove one setting; placement goes back to the built-in default.')
    gone.add_argument('key', choices=('placement',))
    command = sub.add_parser('release', help='Admit release through the current host owner.')
    command.add_argument('--engine', required=True)
    command.add_argument('--placement', required=True)
    command.add_argument('--no-wait', action='store_true')
    command.add_argument('--json', action='store_true')
    command = sub.add_parser('failure', help='Show the local failure receipt of a failed generation (newest by default).')
    command.add_argument('task_id', nargs='?', help='Task id of the failed generation; omit for the newest receipt.')
    command.add_argument('--json', action='store_true')
    command.add_argument('--logs', action='store_true', help='Print the collected failure logs.')
    command.add_argument('--name', help='Print only the named failure log (requires --logs).')
    command = sub.add_parser('inspect', help='Inspect one generation attempt\'s on-disk evidence (read-only).')
    command.add_argument('target', nargs='?',
                         help='A result file or attempt directory, or a task/attempt id; omit for the newest.')
    command.add_argument('--compiled-prompt', action='store_true',
                         help='Include the whole compiled API prompt (large).')
    command.add_argument('--nodes', metavar='FILTER',
                         help='Comma-separated class substrings or exact node ids; returns only those nodes.')
    command.add_argument('--trace', action='store_true', help='Include the terminal and history trace.')
    command.add_argument('--outputs', action='store_true',
                         help='Verify each delivered artifact exists on disk.')
    command.add_argument('--json', action='store_true')
    command = sub.add_parser('import', help='Import a raw ComfyUI API JSON workflow into a canonical bundle.')
    command.add_argument('file', help='Raw ComfyUI API JSON workflow file.')
    command.add_argument('--out', help='Bundle directory (default: workflows/<id>).')
    command.add_argument('--id', dest='workflow_id', metavar='WORKFLOW_ID',
                         help='Workflow id (default: a slug derived from FILE).')
    command.add_argument('--add', action='append', default=[], metavar='URL@COMMIT[:ClassA,ClassB]',
                         help='Pin one custom-node repository at an exact 40-char commit.')
    command.add_argument('--replace', action='store_true', help='Overwrite an existing workflow.py.')
    command.add_argument('--json', action='store_true')
    return parser


def _values(parsed):
    from astrid.core.generation.entries import merge_input_values
    common = {name: getattr(parsed, name, None) for name in (
        'prompt', 'negative_prompt', 'image_ref', 'video_ref', 'audio_ref', 'width', 'height', 'seed',
        'frames', 'fps', 'steps', 'guidance_scale')}
    common = {name: value for name, value in common.items() if value is not None}
    refs = getattr(parsed, "ref", None) or []
    if refs:
        if len(refs) > 4:
            raise ValueError("at most four total image references are supported")
        common["extra_refs"] = [_parse_codex_ref(value) for value in refs]
    named = getattr(parsed, 'named_prompt', None)
    if named is not None:
        if not named.strip():
            raise ValueError('prompt must not be empty')
        if 'prompt' in common:
            raise ValueError('duplicate input values: positional prompt and --prompt')
        common['prompt'] = named
    structured = _json_inputs(parsed.inputs_json) if getattr(parsed, 'inputs_json', None) else {}
    return merge_input_values(common, structured, assignments=parsed.input)


def _parse_codex_ref(value):
    """Parse --ref as PATH [role=TEXT], preserving the caller's ordering."""
    import shlex
    from pathlib import Path

    parts = shlex.split(value)
    if not parts:
        raise ValueError("--ref requires a digest or path")
    source, *annotations = parts
    role = ""
    if annotations:
        if not annotations[0].startswith("role="):
            raise ValueError("--ref optional annotation must use role=TEXT")
        role = " ".join((annotations[0][5:], *annotations[1:])).strip()
        if not role:
            raise ValueError("--ref role must be non-empty text")
    descriptor = {"digest": source, "role": role or "additional reference"}
    if not source.startswith("sha256:") and not (len(source) == 64 and all(c in "0123456789abcdef" for c in source)):
        descriptor = {"path": str(Path(source).expanduser()), "role": role or "additional reference"}
    return descriptor


def _variant_of_value(value: str) -> Any:
    """``--variant-of GEN[:VARIANT]`` in the shape :func:`Destination.parse` reads."""
    text = str(value).strip()
    if not text:
        raise argparse.ArgumentTypeError("--variant-of needs a generation id")
    generation_id, separator, variant_id = text.partition(":")
    if not generation_id.strip():
        raise argparse.ArgumentTypeError("--variant-of needs a generation id")
    if not separator:
        return generation_id
    if not variant_id.strip():
        raise argparse.ArgumentTypeError("--variant-of uses GEN:VARIANT, with a non-empty VARIANT")
    return {"generation_id": generation_id, "variant_id": variant_id}


def _at_value(value: str) -> Any:
    """``--at SECONDS|end``: a finite number of timeline seconds, or ``end``."""
    text = str(value).strip()
    if text == "end":
        return "end"
    try:
        seconds = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("--at takes SECONDS or 'end'") from None
    if not math.isfinite(seconds):
        raise argparse.ArgumentTypeError("--at takes a finite number of seconds or 'end'")
    return seconds


def _destination_options(command, *, timeline: bool = True) -> None:
    """The one ``destination`` flag form, shared by every generate subcommand.

    ``timeline=False`` is for ``generate video``, whose ``--timeline`` already
    names a request template; there a destination is named only by ``--track``
    and ``--at``.
    """
    if timeline:
        command.add_argument('--timeline', action=_Once, metavar='TL',
                             help='Timeline to place the result on (with --track and --at).')
    command.add_argument('--variant-of', dest='variant_of', action=_Once, type=_variant_of_value,
                         metavar='GEN[:VARIANT]',
                         help='Append the result as a variant of this generation, optionally naming one variant.')
    command.add_argument('--promote', action='store_true',
                         help="Make the new variant its generation's main result.")
    command.add_argument('--track', action=_Once, metavar='ID',
                         help='Track on the timeline to place the result on.')
    command.add_argument('--at', dest='at', action=_Once, type=_at_value, metavar='SECONDS|end',
                         help="Start time on the track, or 'end' for the end of that track.")
    command.add_argument('--for', dest='for_seconds', action=_Once, type=float, metavar='SECONDS',
                         help='Length of the placed clip in seconds.')
    command.add_argument('--destination-json', dest='destination_json', action=_Once, metavar='FILE',
                         help='Read the whole destination object from FILE; cannot be combined with the flags above.')


def _destination_value(parsed, parser):
    """The request's ``destination`` object, or ``None``; every form goes through ``Destination.parse``."""
    from astrid.core.generation import destination as destinations
    from astrid.sdk.exceptions import AstridSDKError

    variant_of = getattr(parsed, 'variant_of', None)
    promote = bool(getattr(parsed, 'promote', False))
    timeline = getattr(parsed, 'timeline', None)
    track = getattr(parsed, 'track', None)
    at = getattr(parsed, 'at', None)
    for_seconds = getattr(parsed, 'for_seconds', None)
    path = getattr(parsed, 'destination_json', None)
    # On ``generate video`` ``--timeline`` names a request template unless a
    # track or time says it is a destination, so the two spellings coexist.
    timeline_is_destination = timeline is not None and any(
        value is not None for value in (track, at, for_seconds))
    if timeline is not None and not timeline_is_destination and getattr(parsed, 'modality', None) != 'video':
        parser.error('--timeline requires --track and --at')
    flag_names = [name for name, given in (
        ('--variant-of', variant_of is not None), ('--promote', promote),
        ('--timeline', timeline_is_destination), ('--track', track is not None),
        ('--at', at is not None), ('--for', for_seconds is not None)) if given]
    if path is not None:
        if flag_names:
            parser.error('--destination-json cannot be combined with ' + ', '.join(flag_names))
        try:
            value = json.loads(Path(path).expanduser().read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            parser.error(f'--destination-json {path}: {exc}')
    elif flag_names:
        value = {}
        if variant_of is not None:
            value['variant_of'] = variant_of
        if promote:
            value['primary'] = 'promote'
        if any(name in flag_names for name in ('--timeline', '--track', '--at', '--for')):
            if not timeline_is_destination or track is None or at is None:
                parser.error('--timeline, --track and --at must be given together')
            placement = {'timeline': timeline, 'track': track, 'at': at}
            if for_seconds is not None:
                placement['for'] = for_seconds
            value['timeline'] = placement
    else:
        return None
    try:
        destinations.parse(value)
    except AstridSDKError as exc:
        parser.error(str(exc))
    return value


def _destination_exit_code(payload: Any) -> int:
    """0 when everything the request named was applied, else the partial-failure code (4)."""
    block = payload.get('destination') if isinstance(payload, Mapping) else None
    timeline = block.get('timeline') if isinstance(block, Mapping) else None
    if isinstance(timeline, Mapping) and timeline.get('status') == 'failed':
        return 4
    return 0


def _controls(parsed, *, destination=None):
    controls = {}
    if destination is not None:
        controls['destination'] = destination
    if parsed.no_wait:
        controls['wait'] = False
    if getattr(parsed, 'resume', False):
        controls['resume'] = True
    for name in ('engine', 'consent', 'recovery_path', 'align'):
        value = getattr(parsed, name, None)
        if value is not None and value != []:
            controls[name] = value
    return controls


def _targets_command(parsed):
    from astrid.core.generation.entries import merge_input_values
    inspection = {}
    if (parsed.through != 'compatible' or parsed.compute_device is not None
            or parsed.compute_backend != 'cuda' or parsed.required_operation is not None):
        inspection.update(through=parsed.through, compute_device=parsed.compute_device,
                          compute_backend=parsed.compute_backend, required_operations=parsed.required_operation)
    payload = _generate_facade().targets(placement=parsed.placement, engine=parsed.engine,
        save=parsed.save, inputs=merge_input_values(assignments=parsed.input), **inspection)
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def _defaults_text(payload):
    settings = payload['settings']
    lines = [f"Defaults ({settings['label']}); edit with: {payload['edit']}"]
    for row in payload['slots']:
        entry = f"{row['pack']}/{row['entry']}" if row['entry'] else '(none)'
        lines.append(f"{row['slot']}: {entry}  [{row['source']}: {row['origin']}]")
        for other in row['others']:
            lines.append(f"    also: {other['pack']}/{other['entry']} (priority {other['priority']})")
    if 'restore' in payload:
        previous = payload.get('previous')
        was = f"{previous['pack']}/{previous['entry']}" if previous else 'none'
        lines.append(f"Previous pin: {was}; restore: {payload['restore']}")
    return '\n'.join(lines)


def _defaults_command(parsed):
    generate = _generate_facade()
    with _open_client() as client:
        if parsed.defaults_action == 'set':
            payload = generate.set_default(parsed.kind, parsed.mode, parsed.entry, pack=parsed.pack, client=client)
        elif parsed.defaults_action == 'unset':
            payload = generate.unset_default(parsed.kind, parsed.mode, client=client)
        else:
            payload = generate.defaults(client=client)
    print(json.dumps(payload, indent=2, sort_keys=True) if getattr(parsed, 'json', False) else _defaults_text(payload))
    return 0


def _settings_command(parsed):
    from astrid.core.generation import settings
    with _open_client() as client:
        if parsed.settings_action == 'checkout':
            result = settings.checkout(parsed.file, client)
        elif parsed.settings_action == 'set':
            result = settings.set_placement(parsed.value, client)
        elif parsed.settings_action == 'unset':
            result = settings.unset_placement(client)
        else:
            result = settings.checkin(parsed.file, client)
    if parsed.settings_action in ('set', 'unset'):
        print(_placement_line(parsed.settings_action, result))
    else:
        print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def _placement_line(action, result):
    """One line: what the placement is now, what it replaced, and the command that restores it."""
    def show(placement):
        return json.dumps(placement, sort_keys=True) if placement else 'the built-in default'
    before, now = result['previous'], result['placement']
    # A one-command restore is offered only when it brings back exactly what was there: `set` keeps a
    # device only on an attached placement, and `unset` removes it, so a device is restorable only on undo of set.
    keys = set(before)
    if action == 'unset' and before == now:
        restore = 'nothing to restore; no placement was saved'
    elif before.get('kind') == 'attached' and before.get('endpoint') and keys <= {'kind', 'endpoint', 'policy'} | (
            {'device'} if action == 'set' else set()):
        restore = f"astrid generate settings set placement {before['endpoint']}"
    elif keys <= {'policy'}:
        restore = 'astrid generate settings unset placement'
    else:
        restore = f"none in one command; the previous placement is {show(before)}"
    return f"placement is now {show(now)} (was {show(before)}); restore: {restore}"


def _workflow_comfy_url(parsed: argparse.Namespace) -> dict[str, str]:
    """``comfy_url`` of the attached ComfyUI whose schema describes this workflow, as ``describe --placement`` reads it."""
    from astrid.core.generation import placement as placements
    url = placements.attached_comfy_url(parsed.placement)
    return {'comfy_url': url} if url else {}


def _workflow_command(parsed: argparse.Namespace, *, output=None, parser=None, destination=None) -> int:
    """Route authored workflows through the same target admission as entries."""
    output = sys.stdout if output is None else output
    try:
        # The paid approval and its bound are settled here, before any Runtime
        # connection or source retention, so a mistyped approval or bound is a
        # usage error instead of a refused paid call.
        placement = cli_shared.placement_request(parsed.placement, parsed.approval_ref, parsed.max_lifetime)
    except (TypeError, ValueError) as exc:
        if parser is None:
            raise
        parser.error(str(exc))
    if placement is None:
        # ``auto`` keeps the target route; the facade resolves the saved default.
        placement = "auto"
    placement_kind = placement.get("kind") if isinstance(placement, dict) else placement
    from astrid.core.generation import entries

    try:
        from astrid.sdk.command_timing import timed_call
        values = timed_call("input reads", _values, parsed)
    except (ValueError, OSError) as exc:
        from astrid.core.generation.preflight import generation_error
        raise generation_error(exc, code='input_rejected', details={'field': 'inputs'}) from exc
    from astrid.sdk.generation import _generation_controls
    _generation_controls(engine=parsed.engine, consent=parsed.consent)
    path = Path(parsed.workflow).expanduser()
    if path.is_dir():
        path = path / "workflow.py"
    if parsed.replace and not parsed.as_entry:
        from astrid.core.generation.preflight import generation_error
        raise generation_error(ValueError('--replace requires --as-entry'),
                               code='input_rejected', details={'field': 'replace'})
    if parsed.no_run and not parsed.as_entry:
        raise ValueError('--no-run requires --as-entry')
    if parsed.as_entry and parsed.dry_run:
        # Preview the reusable entry's input contract without demanding the
        # media/prompt or code consent for a particular execution.
        description, _ = entries.resolve_workflow_inputs(path, values, mode=parsed.mode,
                                                         required=False, **_workflow_comfy_url(parsed))
        preview = {
            "dry_run": True,
            "written": False,
            "would_save_entry": parsed.as_entry,
            "replaces_existing": bool(parsed.replace),
            "kind": description.get("kind"),
            "modes": description.get("modes"),
            "inputs": description.get("inputs"),
        }
        print(json.dumps(preview, indent=2, sort_keys=True, default=str), file=output)
        return 0
    saved_code_approvals = None
    if parsed.as_entry:
        from vibecomfy.entries import import_as_entry
        if parsed.replace:
            from inspect import signature
            if 'replace' not in signature(import_as_entry).parameters:
                from astrid.core.generation.preflight import generation_error
                raise generation_error(ValueError('The installed VibeComfy entry API does not support atomic replacement'),
                                       code='missing_dependency', details={'field': 'replace'})
        from astrid.core.generation import placement as placements
        from astrid.core.generation.node_approvals import authorize_nodes
        resolved = placements.validate_placement(placements.resolve_placement(
            placements.request_from_selector(parsed.placement)))
        from astrid.packs.vibecomfy.production_engine import load_workflow_path
        with tempfile.TemporaryDirectory(prefix='astrid-code-consent-') as scratch:
            source_workflow = load_workflow_path(path, scratch, **_workflow_comfy_url(parsed)).resolved.workflow
            source_nodes = entries.engine_table()['comfyui'].workflow_requirements([source_workflow])['extra']['nodes']
        previous = entries.find_entry(parsed.as_entry) if parsed.replace else None
        retry = ['astrid', 'generate', *getattr(parsed, '_invocation_argv', (
            'workflow', str(path), '--as-entry', parsed.as_entry,
            '--placement', parsed.placement or 'auto', *(['--no-run'] if parsed.no_run else [])))]
        saved_code_approvals = authorize_nodes(source_nodes, placement_class=resolved.kind,
            consent=parsed.consent, entry=previous, retry_argv=retry, workflow=source_workflow)
    from astrid.core.generation.placement import is_runpod_placement
    if is_runpod_placement(placement_kind) and not parsed.dry_run and not parsed.no_run:
        # Same order as entries: the local dry run (with its preflight) before a claimed machine
        # is required, and before --as-entry writes anything.
        _generate_facade().workflow(workflow=path, placement=placement, mode=parsed.mode,
            inputs=values, dry_run=True, client=None, project=parsed.project, out=parsed.out,
            **_controls(parsed))
        from astrid.sdk.generation import _require_claimed_machine
        _require_claimed_machine(placement_kind)
    if parsed.as_entry:
        entries.resolve_workflow_inputs(path, values, mode=parsed.mode,
                                        required=not parsed.no_run, **_workflow_comfy_url(parsed))
        from astrid.core.generation.node_approvals import (
            require_approved_nodes,
            write_entry_approvals,
        )

        def approve_staged_entry(staged, revision):
            # Retained additions and the canonical import can change the actual
            # node set. Validate that exact bundle, then attach its records to
            # the same unpublished revision before VibeComfy commits it.
            staged_workflow = entries._load_entry_workflow(staged)
            # A bundle that builds here can still be unreadable later when
            # its declared source member was not carried into the staged
            # revision; refuse publication instead of reporting a save.
            entries.require_declared_source_member(staged_workflow, Path(staged['bundle']))
            actual_nodes = entries.engine_table()['comfyui'].workflow_requirements(
                [staged_workflow])['extra']['nodes']
            approved = require_approved_nodes(actual_nodes, saved_code_approvals, placement_class=resolved.kind)
            write_entry_approvals(revision, approved)

        entry = dict(import_as_entry(path, parsed.as_entry, replace=parsed.replace,
                                     before_publish=approve_staged_entry), source='user-entry')
        if parsed.no_run:
            print(json.dumps({'saved': True, 'ran': False, 'entry': parsed.as_entry,
                              'replaced': bool(parsed.replace)}, indent=2, sort_keys=True), file=output)
            return 0
    def generate(client=None):
        facade = _generate_facade()
        controls = _controls(parsed, destination=destination)
        if not parsed.as_entry:
            return facade.workflow(workflow=path, placement=placement, mode=parsed.mode,
                inputs=values, dry_run=parsed.dry_run, client=client,
                project=parsed.project, out=parsed.out, **controls)
        from astrid.sdk.generation import _explicit_workflow_needs, _load_model_registry
        mode = parsed.mode or (entry['modes'][0] if len(entry['modes']) == 1 else 'workflow')
        selected = entry
        if mode not in entry['modes']:
            selected = dict(entry, modes=[mode], needs=_explicit_workflow_needs(entry['needs']))
        return facade._generate_on_target(registry=_load_model_registry(), model=None,
            mode=mode, modality=selected['kind'], placement=placement, execution=None,
            inputs=values, dry_run=False, workflow_entry=selected,
            client=client, project=parsed.project, out=parsed.out, **controls)
    if parsed.dry_run:
        result = generate()
    else:
        with _open_client() as client:
            result = generate(client)
            if not parsed.no_wait:
                from .delivery import deliver_generation
                result = deliver_generation(result, client=client, out=parsed.out, project=parsed.project)
    if getattr(result, "ok", True) is False:
        from astrid.core.generation.preflight import generation_error
        raise generation_error(getattr(result, 'error', None) or ValueError('Workflow generation failed.'),
                               task_id=getattr(result, 'kernel_task_id', None))
    payload = result.to_dict() if hasattr(result, "to_dict") else result
    print(json.dumps(payload, indent=2, sort_keys=True), file=output)
    # A failed timeline step keeps the generation; exit 4 says "saved, not placed".
    return _destination_exit_code(payload)


def _script_params(value: str | None, parser) -> dict[str, Any]:
    """The ``--params`` object: inline JSON, or ``@FILE`` read as UTF-8."""
    if value is None:
        return {}
    try:
        raw = Path(value[1:]).expanduser().read_text(encoding='utf-8-sig') if value.startswith('@') else value
        params = json.loads(raw)
    except (OSError, ValueError) as exc:
        parser.error(f'--params: {exc}')
        raise  # unreachable: ``parser.error`` always exits, and this keeps ``params`` bound.
    if not isinstance(params, dict):
        parser.error('--params must be a JSON object')
    return params


def _script_field(payload: Any, *names: str, default: Any = None) -> Any:
    """The first present field of an SDK result payload, from a mapping or an object."""
    for name in names:
        value = payload.get(name) if isinstance(payload, Mapping) else getattr(payload, name, None)
        if value not in (None, [], {}):
            return value
    return default


def _script_summary(payload: Any) -> str:
    """A concise human summary: the script's own digest, its binding and its outputs.

    A dry run reports the digest and the code consent token directly; a settled
    run reports them the way every generation result does — through the
    manifest's ``provenance`` record of the bytes that actually ran.
    """
    manifest = _script_field(payload, 'manifest', default={})
    manifest = manifest if isinstance(manifest, Mapping) else {}
    provenance = manifest.get('provenance')
    provenance = provenance if isinstance(provenance, Mapping) else {}
    digest = _script_field(payload, 'script_sha256', 'script_digest') or provenance.get('script_sha256')
    provider = _script_field(payload, 'provider') or manifest.get('provider')
    model = _script_field(payload, 'model', 'model_actual') or manifest.get('model')
    task_id = _script_field(payload, 'task_id', 'kernel_task_id')
    run_dir = _script_field(payload, 'run_dir')
    preview = bool(_script_field(payload, 'dry_run', default=False))
    reported = _script_field(payload, 'image_paths', 'outputs', 'output_path', 'out', 'files', default=())
    outputs = [reported] if isinstance(reported, (str, Path)) else list(reported) if isinstance(reported, (list, tuple, set)) else []
    if not any((digest, provider, model, task_id, run_dir, outputs, preview)):
        # Never flatten a result this summary does not recognise.
        return json.dumps(payload, indent=2, sort_keys=True, default=str)
    lines = []
    if digest:
        lines.append(f"script sha256: {digest}")
    if provider or model:
        lines.append(f"provider: {provider or '(default)'} model: {model or '(default)'}")
    lines.extend(f"output: {path}" for path in outputs)
    if run_dir:
        lines.append(f"run: {run_dir}")
    if task_id:
        lines.append(f"task: {task_id}")
    if preview:
        # The preview is the whole point of ``--dry-run``: show the digest, the
        # code consent token and the settlement effect exactly as they would be sent.
        token = _script_field(payload, 'code_consent_token')
        lines.append('dry run: nothing was executed and no provider was called')
        if token:
            lines.append(f"re-run with: --consent {token}")
        lines.append(json.dumps(payload, indent=2, sort_keys=True, default=str))
    return "\n".join(lines)


def _script_command(parsed: argparse.Namespace, *, output=None, parser=None, destination=None) -> int:
    """``generate script``: run one ad-hoc script under host admission and code consent.

    The CLI stays thin: it settles the ``--params`` object and the call bound,
    then hands the script path to the facade, which snapshots the bytes, requires
    the person's code consent and admits every ``post()`` call.
    """
    output = sys.stdout if output is None else output
    if parser is None:
        parser = _GenerationParser(prog='astrid generate script')
    params = _script_params(parsed.params, parser)
    if parsed.max_calls is None or parsed.max_calls < 1:
        parser.error('--max-calls must be >= 1')
    facade = _generate_facade()

    def run(client=None):
        return facade.script(
            parsed.script,
            project=parsed.project,
            provider=parsed.provider,
            model=parsed.model,
            prompt=parsed.prompt or "",
            params=params,
            max_calls=parsed.max_calls,
            placement=parsed.placement,
            approval_ref=parsed.approval_ref,
            consent=tuple(getattr(parsed, "consent", ()) or ()),
            location=parsed.location,
            vertex_project=parsed.vertex_project,
            out=parsed.out,
            destination=destination,
            dry_run=bool(parsed.dry_run),
            wait=not getattr(parsed, "no_wait", False),
            client=client,
            recovery_path=getattr(parsed, "recovery_path", None),
        )

    if parsed.dry_run:
        result = run()
    else:
        with _open_client() as client:
            result = run(client)
            if not getattr(parsed, "no_wait", False):
                from .delivery import deliver_generation
                result = deliver_generation(result, client=client, out=parsed.out, project=parsed.project)
    if getattr(result, "ok", True) is False:
        from astrid.core.generation.preflight import generation_error
        raise generation_error(getattr(result, 'error', None) or ValueError('Script generation failed.'),
                               task_id=getattr(result, 'kernel_task_id', None))
    payload = result.to_dict() if hasattr(result, "to_dict") else result
    if getattr(parsed, 'json', False):
        print(json.dumps(payload, indent=2, sort_keys=True, default=str), file=output)
    else:
        print(_script_summary(payload), file=output)
    # A failed timeline placement keeps the generation; exit 4 says "saved, not placed".
    return _destination_exit_code(payload)


def _land_command(parsed, *, output=None, parser=None) -> int:
    """``generate land TASK_ID --timeline … --track … --at …``: retry only the timeline step.

    The generation is already saved; this runs only the placement, idempotent by
    task id, so running it twice adds no second clip.
    """
    from astrid.core.generation import destination as destinations
    from astrid.core.generation.preflight import generation_error
    from astrid.sdk.exceptions import AstridSDKError

    output = sys.stdout if output is None else output
    value = {'timeline': {'timeline': parsed.timeline, 'track': parsed.track, 'at': parsed.at}}
    if parsed.for_seconds is not None:
        value['timeline']['for'] = parsed.for_seconds
    try:
        destination = destinations.parse(value)
    except AstridSDKError as exc:
        parser.error(str(exc))
    with _open_client() as client:
        try:
            block = destinations.land(client, parsed.task_id, destination)
        except AstridSDKError as exc:
            raise generation_error(exc, task_id=parsed.task_id) from exc
    if getattr(parsed, 'json', False):
        print(json.dumps(block, indent=2, sort_keys=True), file=output)
    else:
        from .delivery import print_destination
        print_destination({'destination': block}, output=output)
    # 0 once the clip is on the committed head; 4 keeps the retry visible.
    return 4 if block['timeline']['status'] == 'failed' else 0


def _job_command(argv: list[str], *, output=None) -> int:
    """``generate <entry> --placement local --job FILE --out DIR --json``: the pod-side run."""
    output = sys.stdout if output is None else output
    parser = _GenerationParser(prog='astrid generate', description='Run one machine job file locally.')
    parser.json_errors = '--json' in argv
    parser.add_argument('entry')
    parser.add_argument('--placement', required=True, choices=('local',))
    parser.add_argument('--job', required=True, metavar='FILE')
    parser.add_argument('--out', required=True)
    parser.add_argument('--mode')
    parser.add_argument('--align', choices=('align', 'check', 'trust'),
                        help="Override the job's align mode.")
    parser.add_argument('--json', action='store_true')
    parsed = parser.parse_args(argv)
    from astrid.core.contracts.errors import AstridError
    from astrid.core.generation.local_job import JobInputError, run_job
    from astrid.core.generation.progress import write_progress
    try:
        result = run_job(parsed.entry, parsed.job, parsed.out, mode=parsed.mode, align=parsed.align)
    except AstridError:
        # Preserve the typed failure for main's structured JSON renderer.
        raise
    except JobInputError as exc:
        parser.error(str(exc))
    write_progress('done')
    print(json.dumps(result, indent=2, sort_keys=True, default=str), file=output)
    return 0


def _main(argv: list[str], *, output=None) -> int:
    """Parse one request and call its existing public SDK method exactly once."""
    if output is None:
        output = _generation_output.get()
    # A media id given as --audio-ref is written to a file that must outlive generation.
    with contextlib.ExitStack() as stack:
        from .consent import consent_command
        stack.enter_context(consent_command(argv))
        return _main_request(argv, stack, output=output)


def _media_ref_file(parsed, ref: str, stack) -> tuple[str, str]:
    """Write a project media id or digest to a file for generation, as timelines transcripts run does.

    Returns ``(path, digest)``. The file lives until ``stack`` closes.
    """
    import hashlib
    import tempfile

    from astrid.sdk.media_handles import resolve_media_handle

    if not parsed.project:
        raise ValueError(f"--audio-ref {ref!r} is not a file; a media id needs --project")
    with _open_client() as client:
        descriptor, _ = resolve_media_handle(client, parsed.project, ref)
        digest = descriptor["digest"]
        raw = client.media.read_bytes(digest)
    if "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("media bytes do not match their digest")
    workdir = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="astrid-audio-ref-")))
    path = workdir / Path(str(descriptor.get("filename") or "media.bin")).name
    path.write_bytes(raw)
    return str(path), digest


def _main_request(argv: list[str], stack, *, output=None) -> int:
    output = sys.stdout if output is None else output
    if '--job' in argv and argv[:1] != ['requirements']:
        if output is sys.stdout:
            return _job_command(argv)
        return _job_command(argv, output=output)
    from astrid.sdk.command_timing import stage
    with stage("argument parsing"):
        parser = _parser(_context_description(argv), include_requirements=True)
        def configure(parser):
            parser.json_errors = '--json' in argv or argv[:1] == ['requirements']
            parser.requirements_errors = argv[:1] == ['requirements']
            for action in parser._actions:
                if isinstance(action, argparse._SubParsersAction):
                    for child in action.choices.values():
                        configure(child)
        configure(parser)
        parsed = parser.parse_args(argv)
        parsed._invocation_argv = tuple(argv)
    from astrid.core.generation.placement import is_runpod_placement
    if parsed.modality == 'templates':
        from . import templates
        if parsed.template_command == 'list':
            for name, _, document in templates.installed():
                print(f"{name}\t{document['template']['purpose']}", file=output)
        else:
            print(json.dumps(templates.find(parsed.name), indent=2, sort_keys=True), file=output)
        return 0
    if parsed.modality == 'list':
        from astrid.core.generation.listing import main as list_main
        return list_main(argv)
    if parsed.modality == 'align':
        from astrid.core.generation.asset_alignment import main as align_main
        return align_main(parsed)
    if parsed.modality == 'requirements':
        from astrid.core.generation.requirements import main as requirements_main
        return requirements_main(parsed, output=output)
    if parsed.modality == 'requirements-enroll':
        from astrid.core.generation.requirements_enrollment import main as enroll_main
        return enroll_main(parsed, output=output)
    if parsed.modality == 'fetch-models':
        from astrid.core.generation.asset_gaps import main as fetch_models_main
        return fetch_models_main(parsed)
    if parsed.modality == 'install-comfyui':
        from astrid.core.generation import comfy_portable
        if parsed.destination is None:
            parsed.destination = comfy_portable.default_destination(os.environ, sys.platform)
        return comfy_portable.main(parsed, stderr=sys.stderr)
    if parsed.modality == 'targets':
        return _targets_command(parsed)
    if parsed.modality == 'defaults':
        return _defaults_command(parsed)
    if parsed.modality == 'scan':
        from astrid.packs.vibecomfy.local import main as scan_main
        return scan_main(['scan', '--ports', parsed.ports])
    if parsed.modality == 'settings':
        return _settings_command(parsed)
    if parsed.modality == 'launch':
        payload = _generate_facade().launch(placement=parsed.placement, engine=parsed.engine,
            consent=parsed.consent, timeout=parsed.timeout)
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 2 if payload['status'] == 'blocked' else 0
    if parsed.modality == 'failure':
        return _failure_command(parsed)
    if parsed.modality == 'inspect':
        return _inspect_command(parsed, output=output)
    if parsed.modality == 'import':
        return _import_command(parsed, output=output)
    if parsed.modality == 'release':
        with _open_client() as client:
            result = _generate_facade().release(engine=parsed.engine, placement=parsed.placement,
                                               client=client, wait=not parsed.no_wait)
        if getattr(result, 'ok', True) is False:
            from astrid.core.generation.preflight import generation_error
            raise generation_error(getattr(result, 'error', None) or ValueError('Release admission failed'),
                                   task_id=getattr(result, 'kernel_task_id', None))
        payload = result.to_dict() if hasattr(result, 'to_dict') else result
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if parsed.modality == "describe":
        if parsed.intent and parsed.placement is not None:
            parser.error('--intent requires an entry description without --placement')
        if parsed.gpu and parsed.placement is None:
            parser.error("--gpu requires target describe with --placement runpod")
        _validate_datacenter(parsed.placement, parsed.datacenter, parser)
        if parsed.datacenter and parsed.placement is None:
            parser.error("--datacenter requires target describe with --placement runpod")
        # A saved workflow described against an attached ComfyUI converts against that server's schema (read-only).
        comfy_url = _attached_workflow_endpoint(parsed)
        if parsed.placement is not None and not comfy_url:
            if parsed.entry is not None or parsed.workflow is not None:
                parser.error('target describe cannot also select an entry or workflow')
            placement = cli_shared._gpu_placement(parsed.placement, parsed.gpu, parser)
            with _open_client() as client:
                description = _generate_facade().describe(placement=placement, engine=parsed.engine, client=client,
                    **({"datacenter": parsed.datacenter} if parsed.datacenter is not None else {}),
                    **({'max_hourly_usd': parsed.max_hourly_usd} if parsed.max_hourly_usd is not None else {}))
            print(json.dumps(description, indent=2, sort_keys=True))
            return 0
        from astrid.core.generation.entries import describe_entry
        try:
            if bool(parsed.entry) == bool(parsed.workflow):
                raise ValueError('describe requires a workflow path or catalog entry ID')
            if parsed.workflow:
                path = Path(parsed.workflow).expanduser()
                if path.exists():
                    from astrid.core.generation.entries import describe_workflow
                    description = describe_workflow(path, mode=parsed.mode, comfy_url=comfy_url)
                else:
                    from astrid.core.generation.listing import catalog_rows
                    if not any(row['id'] == parsed.workflow for row in catalog_rows()):
                        raise ValueError(
                            f"{parsed.workflow!r} is neither an existing workflow path nor a known catalog entry ID"
                        )
                    description = describe_entry(parsed.workflow, mode=parsed.mode,
                        **({'intent': True} if parsed.intent else {}))
            else:
                from astrid.core.generation.entries import describe_grouped
                description = (describe_grouped(parsed.entry, parsed.mode)
                               or describe_entry(parsed.entry, mode=parsed.mode,
                                                 **({'intent': True} if parsed.intent else {})))
        except (ValueError, KeyError) as exc:
            parser.error(str(exc))
        print(json.dumps(description, indent=2, sort_keys=True) if parsed.json
              else _intent_groups(description) if parsed.intent else _entry_help(description))
        return 0
    if parsed.modality == 'land':
        return _land_command(parsed, output=output, parser=parser)
    destination = _destination_value(parsed, parser)
    if parsed.modality == "workflow":
        return _workflow_command(parsed, output=output, parser=parser, destination=destination)
    if parsed.modality == "script":
        return _script_command(parsed, output=output, parser=parser, destination=destination)
    if parsed.model and parsed.entry and parsed.model != parsed.entry:
        parser.error("--model and --entry select different generation entries")
    if parsed.modality == 'audio' and parsed.mode == 'workflow' and not parsed.entry:
        parser.error("--mode workflow requires --entry NAME for a saved raw audio workflow")
    if parsed.prompt is not None and not parsed.prompt.strip():
        parser.error("prompt must not be empty")
    if (parsed.width is None) != (parsed.height is None):
        parser.error("--width and --height must be supplied together")
    if parsed.width is not None and (parsed.width <= 0 or parsed.height <= 0):
        parser.error("--width and --height must be positive")
    try:
        from astrid.sdk.command_timing import timed_call
        values = timed_call("input reads", _values, parsed)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    codex_inputs = {}
    if parsed.modality == "image" and parsed.execution == "codex":
        for source, codex_key in (("model", "codex_model"), ("reasoning", "reasoning")):
            if source in values:
                codex_inputs[codex_key] = values.pop(source)
    template_source = None
    if parsed.modality == 'video':
        # ``--timeline`` is a destination only with ``--track``/``--at``; alone it
        # is the request template's timeline, which needs ``--template``.
        timeline_is_destination = isinstance(destination, dict) and 'timeline' in destination
        if not parsed.template and (parsed.set or parsed.from_shot or parsed.write
                                    or (parsed.timeline and not timeline_is_destination)):
            parser.error('--set, --from-shot, --timeline and --write require --template')
        if parsed.template:
            if not parsed.entry:
                parser.error('--template requires --entry')
            if 'request' in values:
                parser.error('--template cannot be combined with a request input')
            from . import templates
            shot = None
            if parsed.from_shot:
                if not parsed.project or not parsed.timeline:
                    parser.error('--from-shot requires --project and --timeline')
                from astrid.sdk.shot_plan import _open, read_plan, resolve_shot
                with _open_client() as client:
                    bundle = _open(client, parsed.project, parsed.timeline)
                sid = resolve_shot(bundle, parsed.from_shot)
                occurrences = [row for row in bundle.get('placements', []) if row.get('shot_id') == sid]
                selected = [row for row in occurrences if row.get('occurrence_id') == parsed.from_shot]
                if not selected and len(occurrences) == 1:
                    selected = occurrences
                if len(selected) != 1:
                    parser.error('shot has multiple occurrences; use an occurrence id: ' + ', '.join(str(row.get('occurrence_id')) for row in occurrences))
                occurrence = dict(selected[0])
                recipe_document = templates.find(parsed.template)
                if any(next(iter(h.get('source', {})), None) == 'occurrence' and next(iter(h['source'].values()), None) in ('media', 'range') for h in recipe_document['template']['holes']):
                    try:
                        occurrence.update(templates.occurrence_media(bundle['shots'][sid], occurrence))
                    except ValueError as exc:
                        hole = next(h for h in recipe_document['template']['holes'] if h.get('source', {}).get('occurrence') in ('media', 'range'))
                        raise ValueError(f"hole {hole['name']!r} (source {hole['source']!r}): {exc}") from exc
                shot = {'shot': read_plan(bundle['shots'][sid]) or {}, 'occurrence': occurrence}
                template_source = {'project': parsed.project, 'timeline': parsed.timeline,
                                   'shot': sid, 'occurrence': occurrence}
                if 'media' in occurrence:
                    from .entries import read_file_map_document
                    asset_map = read_file_map_document(values.get('asset_map'), allow_output_handles=True, allow_empty=True)
                    resolved = asset_map.get(occurrence['media']) if isinstance(asset_map, dict) else None
                    template_source['resolved_asset'] = resolved or occurrence['media']
            document = templates.fill(templates.find(parsed.template), parsed.set, shot)
            serialized = json.dumps(document, indent=2, ensure_ascii=False) + '\n'
            if parsed.write:
                Path(parsed.write).expanduser().write_text(serialized, encoding='utf-8')
                print(parsed.write, file=output)
                return 0
            import tempfile
            path = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='astrid-template-'))) / 'request.json'
            path.write_text(serialized, encoding='utf-8')
            values['request'] = str(path)
    media_id = None
    audio_ref = values.get('audio_ref')
    if parsed.modality == 'audio' and audio_ref is not None and not Path(str(audio_ref)).expanduser().is_file():
        try:
            values['audio_ref'], media_id = _media_ref_file(parsed, str(audio_ref), stack)
        except Exception as exc:  # noqa: BLE001 - a bad media reference is a usage error, whatever the Runtime said
            parser.error(f"--audio-ref {audio_ref!r} is neither a file nor a readable project media id: {exc}")
    description = None
    if parsed.inputs_json:
        if not (parsed.entry or parsed.model):
            parser.error("--inputs-json requires --entry or --model")
    selector = parsed.entry or parsed.model
    discovery = None
    if selector:
        from astrid.sdk.command_timing import timed_call

        from .entries import _EntryDiscovery
        discovery = timed_call("entry discovery", _EntryDiscovery)

    selection = None
    if parsed.entry or parsed.inputs_json:
        try:
            from astrid.sdk.command_timing import timed_call

            from .entries import grouped_rows_for
            if parsed.entry and grouped_rows_for(selector):
                # A grouped tool: the one selection every later step carries (describe, dry run, submission).
                description, selection = timed_call("entry lookup", _grouped_request, parsed, values)
            else:
                description, values = timed_call("entry lookup", discovery.resolve_entry_inputs,
                    selector, values,
                    mode=parsed.mode, kind=parsed.modality)
        except (ValueError, KeyError, TypeError) as exc:
            if parser.json_errors:
                from astrid.sdk.generation import GenerationInputError
                try:
                    context = discovery.describe_entry(selector, mode=parsed.mode)
                except (ValueError, KeyError):
                    context = None
                raise GenerationInputError(str(exc), entry=context) from exc
            parser.error(str(exc))
    elif 'prompt' not in values and not ('audio_modes' in _KIND_SPEC[parsed.modality] and values):
        parser.error("prompt is required unless declared entry inputs are supplied")
    values.update(codex_inputs)
    from astrid.sdk.exceptions import AstridSDKError

    try:
        # The approved call and its bound are decided here, before any Runtime
        # connection: an unusable approval must not reach a paid transport.
        placement = cli_shared.placement_request(parsed.placement, parsed.approval_ref, parsed.max_lifetime)
    except (TypeError, ValueError) as exc:
        parser.error(str(exc))
    if placement is None:
        # ``auto`` keeps the target route; the facade resolves the saved default.
        placement = "auto"
    kwargs: dict[str, Any] = {
        "placement": placement,
        "dry_run": parsed.dry_run,
        **values,
        **_controls(parsed, destination=destination),
    }
    if parsed.entry:
        kwargs["entry"] = parsed.entry
        if selection is not None:
            # Submission re-resolves the tool and must land on what this command validated.
            kwargs["expect_selection"] = selection['digest']
    else:
        kwargs["model"] = parsed.model
    for name in ("mode", "execution", "project", "out"):
        value = getattr(parsed, name)
        if value is not None:
            kwargs[name] = value
    if description is not None:
        kwargs["mode"] = description["mode"]
    elif parsed.width is not None:
        kwargs.pop("width")
        kwargs.pop("height")
        kwargs[_KIND_SPEC[parsed.modality]['dimension_key']] = f"{parsed.width}x{parsed.height}"
    if (is_runpod_placement(parsed.placement) and not parsed.dry_run
            and not getattr(parsed, 'no_run', False)):
        from astrid.sdk.generation import _require_claimed_machine, offline_request_preflight
        if discovery is not None:
            # An explicit entry is refused locally, with the invocation preflight a submission runs,
            # before a claimed machine is required. No facade or Runtime is touched on the way.
            offline_request_preflight(
                selection['entry'] if selection is not None else selector, mode=kwargs.get('mode'),
                inputs=selection['inputs'] if selection is not None else values, discovery=discovery)
        _require_claimed_machine(parsed.placement)
    from .delivery import admitted_project, open_url_for
    admitted = None
    transcription_run = None
    transcribing = parsed.modality == 'audio' and kwargs.get('mode') == 'transcribe'
    try:
        facade = _generate_facade()
        from astrid.sdk.generation import GenerationFacade, _prompt_only_video
        if discovery is not None and isinstance(facade, GenerationFacade):
            generate = facade._typed_command(parsed.modality, discovery)
        else:
            generate = getattr(facade, parsed.modality)
        requirements = None
        if parsed.dry_run:
            from .entries import inspect_entry_inputs
            row = discovery.find_entry(selection['entry'] if selection is not None else selector) if discovery is not None else None
            requirements = inspect_entry_inputs(row, selection['inputs'] if selection is not None else values)
        if (parsed.dry_run and not (requirements and requirements.handle_ids)) or (_KIND_SPEC[parsed.modality].get('prompt_only_guard') and _prompt_only_video(
                model=parsed.model, entry=parsed.entry, inputs=values)):
            # Let the facade refuse before opening a Runtime connection.
            result = generate(**kwargs)
        elif description is not None and description["source"] == "action" and not is_runpod_placement(parsed.placement):
            # Action-backed entries are validated (and refused, fail-closed) by the SDK
            # before any Runtime is needed; never open one ahead of that.
            result = generate(**kwargs)
        else:
            try:
                client_scope = _open_client()
            except AstridSDKError:
                if not is_runpod_placement(parsed.placement) and _no_generation_target(parsed.placement, repo=kwargs.get('project_root'), client=None):
                    # No workspace and no engine or ComfyUI: the target guidance
                    # (the refusal a dry run gives) is the actionable answer.
                    generate(**{**kwargs, "dry_run": True})
                raise
            with client_scope as client:
                result = generate(client=client, **kwargs)
                if not parsed.no_wait:
                    from .delivery import deliver_generation
                    result = deliver_generation(result, client=client, out=parsed.out, project=parsed.project,
                                                output=output if not (parsed.json or parsed.dry_run) else None)
                    if transcribing:
                        transcription_run = _transcription_run_id(client, result)
                else:
                    admitted = admitted_project(
                        result.to_dict() if hasattr(result, 'to_dict') else result,
                        explicit=parsed.project, client=client)
    except AstridSDKError as sdk_exc:
        # Preserve target/model problem codes and recovery guidance at the
        # gateway boundary instead of treating a typed SDK failure as a bug.
        from astrid.core.generation.preflight import generation_error
        error: Exception = sdk_exc
        selector = ['--entry', parsed.entry or parsed.model] if parsed.entry or parsed.model else []
        raise generation_error(error, fixes=[{
            'argv': ['astrid', 'generate', 'describe', *selector] if selector else
                    ['astrid', 'generate', 'targets', '--placement', parsed.placement],
            'scope': 'read_only', 'details': {'guidance': getattr(error, 'fix', None)}}]) from error
    if getattr(result, "ok", True) is False:
        from astrid.core.generation.preflight import generation_error
        error = getattr(result, 'error', None) or {
            'code': 'generation_failed', 'message': 'Generation did not succeed.'}
        raise generation_error(error, task_id=getattr(result, 'kernel_task_id', None))
    payload = result.to_dict() if hasattr(result, "to_dict") else result
    if template_source is not None and parsed.dry_run and isinstance(payload, dict):
        payload = {**payload, 'template_source': template_source}
    if admitted and isinstance(payload, dict):
        # An admitted generation names its project's link; the App shows the output there once it finishes.
        payload = {**payload, 'open_url': open_url_for(admitted)}
    if transcription_run and isinstance(payload, dict):
        # The same run id timelines transcripts import --from-run takes, with the media it transcribed.
        payload = {**payload, 'run_id': transcription_run, **({'media_id': media_id} if media_id else {})}
    if parsed.json or parsed.dry_run or not isinstance(payload, dict):
        print(json.dumps(payload, indent=2, sort_keys=True), file=output)
    elif parsed.no_wait:
        task_id = payload.get('kernel_task_id') or payload.get('task_id')
        print(f'task: {task_id}' if task_id else json.dumps(payload, sort_keys=True), file=output)
    else:
        print(f"{parsed.modality} generation complete", file=output)
        for path in payload.get("image_paths", []):
            print(path, file=output)
        if payload.get("run_dir"):
            print(f"run: {payload['run_dir']}", file=output)
        if payload.get('run_id'):
            print(f"transcription run: {payload['run_id']}", file=output)
            media = payload.get('media_id') or '<media-id>'
            print(f"import: astrid timelines transcripts import {media} --project <project> --from-run {payload['run_id']}", file=output)
    # A failed timeline step keeps the generation; exit 4 says "saved, not placed".
    return _destination_exit_code(payload)


def _transcription_run_id(client, result):
    """The Runtime run a transcription names, found by the same helper timelines transcripts run uses."""
    from astrid.sdk.transcript_run import transcription_run_id

    payload = result.to_dict() if hasattr(result, 'to_dict') else result
    try:
        return transcription_run_id(client, payload)
    except ValueError as exc:
        print(f'warning: {exc}; import it later with timelines transcripts import --from-run', file=sys.stderr)
        return None


def _failure_command(parsed) -> int:
    """Print one local failure receipt; it reads only the receipt file, never a machine."""
    from astrid.core._shared.log_redaction import redact_log
    from astrid.packs.runpod import failure_receipt
    path = failure_receipt.find_receipt(parsed.task_id)
    if path is None:
        what = f"task {parsed.task_id}" if parsed.task_id else "any failed generation"
        print(redact_log(f"no failure receipt for {what}"), file=sys.stderr)
        return 1
    receipt = json.loads(path.read_text(encoding="utf-8"))
    selected_name = getattr(parsed, 'name', None)
    if not selected_name:
        print(json.dumps(failure_receipt.redact_for_display(receipt), indent=2, sort_keys=True)
              if parsed.json else failure_receipt.render(receipt))
    if parsed.logs or getattr(parsed, 'name', None):
        logs = sorted(receipt.get('logs', []), key=failure_receipt.log_order)
        name = selected_name
        if name:
            logs = [log for log in logs if log.get('name') == name]
            if not logs or logs[0].get('missing') or not logs[0].get('path'):
                print(redact_log(f"failure log '{name}' is absent from this receipt"), file=sys.stderr)
                return 1
        for log in logs:
            if log.get('missing') or not log.get('path'):
                if name:
                    print(redact_log(f"failure log '{name}' is unavailable"), file=sys.stderr)
                    return 1
                continue
            print(redact_log(f"==> {log['name']} <=="))
            try:
                print(redact_log(Path(log['path']).read_text(encoding='utf-8', errors='replace')), end='')
            except OSError as exc:
                print(redact_log(f"failure log '{log['name']}' unavailable ({type(exc).__name__})"), file=sys.stderr)
                if name:
                    return 1
    return 0


def _kept_failure(before: set[tuple[str | None, int | None]], *, kind: str = 'runpod') -> None:
    """Read only the bounded owner result after a failed RunPod command."""
    try:
        from astrid.core.generation.placement import _runpod_leases
        for row in _runpod_leases(kind):
            last = row.get('last_job') or {}
            identity = (row.get('lease'), last.get('generation'))
            if (identity in before or not row.get('live') or row.get('state') != 'idle'
                    or last.get('outcome') != 'failed'):
                continue
            facts = last.get('failure') or {}
            summary = ', '.join(f'{name}={facts[name]}' for name in
                                ('exception', 'stage', 'code', 'category', 'node_id', 'node_class', 'field', 'constraint')
                                if name in facts)
            details = [f"Reason: {facts['issue_message']}"] if isinstance(facts.get('issue_message'), str) else []
            if isinstance(facts.get('logs_dir'), str):
                details.append(f"logs: {facts['logs_dir']}")
            print(f"Failure: {summary or 'unknown'}. machine {row['id']} kept until "
                  f"{cli_shared._when(row['release_at'])} UTC (cost so far ${row['cost_usd']:.2f}); "
                  f"reuse it or run `astrid machines release {row['id']}`"
                  + ("; " + "; ".join(details) if details else ""), file=sys.stderr)
    except Exception:  # noqa: BLE001 - best-effort fallback; diagnostic at debug, never a user-facing traceback
        _logger.debug("Could not read the retained failure context", exc_info=True)


def _redacted_paths(payload: Mapping[str, Any], keys: Sequence[str]) -> dict[str, Any]:
    """One path spelling for both streams, so stderr and stdout never disagree."""
    from astrid.core._shared.log_redaction import redact_log

    def redact(value: Any) -> Any:
        if isinstance(value, str):
            return redact_log(value)
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, Mapping):
            return {name: redact(item) for name, item in value.items()}
        return value

    return {**payload, **{key: redact(payload[key]) for key in keys if key in payload}}


def _inspect_command(parsed, *, output) -> int:
    """Read one attempt's evidence; a settled run is read back through Runtime."""
    from astrid.core._shared.log_redaction import redact_log
    from astrid.core.contracts.errors import redact_credential_data
    from astrid.core.generation import inspect_run

    try:
        payload = inspect_run.inspect_attempt(
            parsed.target, compiled_prompt=parsed.compiled_prompt, nodes=parsed.nodes,
            trace=parsed.trace, outputs=parsed.outputs,
        )
    except inspect_run.InspectError as exc:
        message = redact_log(str(exc))
        if parsed.json:
            print(json.dumps({'ok': False, 'error': message}, indent=2, sort_keys=True), file=output)
        print(message, file=sys.stderr)
        return 1
    payload = _redacted_paths(payload, ("source", "compiled_prompt_source"))
    if parsed.json:
        # Order is the contract: ``warnings`` is always the first key, so do not sort.
        print(json.dumps(redact_credential_data(payload), indent=2), file=output)
    else:
        print(inspect_run.render_summary(payload), file=output)
    return 0


def _import_command(parsed, *, output) -> int:
    """Write a canonical VibeComfy bundle from a raw ComfyUI API JSON file."""
    from astrid.core._shared.log_redaction import redact_log
    from astrid.core.generation import inspect_run

    try:
        payload = inspect_run.import_workflow_file(
            parsed.file, out=parsed.out, workflow_id=parsed.workflow_id,
            add=parsed.add, replace=parsed.replace,
        )
    except (inspect_run.InspectError, ValueError, OSError) as exc:
        message = redact_log(str(exc) or type(exc).__name__)
        if parsed.json:
            print(json.dumps({'ok': False, 'error': message}, indent=2, sort_keys=True), file=output)
        print(message, file=sys.stderr)
        return 1
    payload = _redacted_paths(payload, ("bundle_dir", "workflow_path", "then_argv",
                                        "template_argv", "next_step", "fixes"))
    if parsed.json:
        print(json.dumps(payload, indent=2, sort_keys=True), file=output)
    else:
        print(inspect_run.render_import_summary(payload), file=output)
    return 0


def subcommand_names() -> tuple[str, ...]:
    """Every subcommand this CLI defines, read from its own parser."""
    for action in _parser(include_requirements=True)._actions:
        if isinstance(action, argparse._SubParsersAction):
            return tuple(action.choices)
    return ()


def main(argv: list[str] | None = None, *, dispatch_marks: tuple[float, float] | None = None) -> int:
    stdout = sys.stdout
    entry = time.monotonic()
    if dispatch_marks is None:
        lease = _dispatch_marks.get()
        dispatch_marks = lease[0] if lease is not None else None
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in {"image", "video", "audio", "workflow", "script"} or any(arg in {"-h", "--help"} for arg in argv):
        token = _generation_output.set(stdout)
        try:
            return _main_with_errors(argv)
        finally:
            _generation_output.reset(token)
    from astrid.console import startup_marks
    from astrid.sdk.command_timing import (
        TimingCollector,
        TimingOutput,
        print_cache_events,
        print_timings,
        timing_scope,
    )
    marks = startup_marks()
    if marks is None:
        marks = (entry, "command entry", None, None)
    collector = TimingCollector(started=marks[0], startup=(*marks, entry),
                                startup_child=("dispatch", *dispatch_marks) if dispatch_marks else None)
    result_output = TimingOutput(stdout, collector, include_collector_span=True) if '--timings' in argv else stdout
    token = _generation_output.set(result_output)
    try:
        with timing_scope(collector):
            return _main_with_errors(argv)
    finally:
        _generation_output.reset(token)
        if '--timings' in argv:
            print_timings(collector.snapshot())
            print_cache_events(collector.cache_event_snapshot())


def _main_with_errors(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    output = _generation_output.get()
    if output is None:
        output = sys.stdout
    before: set[tuple[str | None, int | None]] = set()
    selected = argv[argv.index('--placement') + 1:][:1] if '--placement' in argv else []
    kind = selected[0] if selected else ''
    preview = argv[:1] == ['requirements']
    # Only a named placement needs the placement model, and only a failure needs
    # the error bridge. Keeping both off the parse/help path is Plan 54 SP-27.
    runpod = False
    if kind and not preview:
        from astrid.core.generation.placement import is_runpod_placement

        runpod = is_runpod_placement(kind)
    if runpod:
        try:
            from astrid.core.generation.placement import _runpod_leases
            before = {(row.get('lease'), (row.get('last_job') or {}).get('generation'))
                      for row in _runpod_leases(kind)}
        except Exception:  # noqa: BLE001 - diagnostic snapshots cannot block generation admission.
            _logger.debug("Could not snapshot leases before the command", exc_info=True)
    try:
        scope = nullcontext()
        if preview or '--dry-run' in argv:
            from astrid.core.pack.discovery import pack_discovery_scope
            scope = pack_discovery_scope()
        token = _generation_output.set(output)
        try:
            with scope:
                # Keep the original one-argument call shape for embedders and
                # tests that replace _main; the real implementation reads the
                # captured stream from this context and passes it onward.
                return _main(argv)
        finally:
            _generation_output.reset(token)
    except (RuntimeError, ValueError, OSError, ImportError) as exc:
        from astrid.core.generation.preflight import generation_error
        from astrid.sdk.generation import _NO_MACHINE

        if preview:
            from astrid.core.generation.preflight import GenerationReadinessError
            # Only the already-sanitized preview/producer refusal crosses this
            # public boundary. Do not print parser/source/target tracebacks.
            error = exc if isinstance(exc, GenerationReadinessError) else generation_error(
                ValueError('Requirements preview could not plan the supplied data.'), code='public_plan_invalid_data')
            print(json.dumps(error.to_envelope(), indent=2, sort_keys=True), file=output)
            return 2
        if str(exc) == _NO_MACHINE:
            print(str(exc), file=sys.stderr)
            return 2
        if runpod:
            _kept_failure(before, kind=kind)
        error = generation_error(exc, code='missing_dependency' if isinstance(exc, ImportError) else None)
        if '--json' in argv:
            from astrid.core.contracts.errors import AstridError, redact_credential_data
            from astrid.core.generation.local_job import JobFileError
            from astrid.sdk.exceptions import AstridSDKError
            if not isinstance(exc, (AstridError, AstridSDKError, JobFileError, ImportError)):
                import traceback
                diagnostic = ''.join(traceback.format_exception(exc, chain=True))
                print(redact_credential_data(diagnostic), file=sys.stderr, end='')
            print(json.dumps(error.to_envelope(), indent=2, sort_keys=True), file=output)
            return 2
        raise error from exc
    except BaseException:
        if runpod:
            _kept_failure(before, kind=kind)
        raise


if __name__ == "__main__":
    raise SystemExit(main())

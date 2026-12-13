"""The working-copy verbs other than edit: lint, lines, words, discard and duplicate.

``lint`` runs every registered check over the picture cuts (the working copy by default); ``lines`` and ``words``
read the narration; ``discard`` drops a working copy; ``duplicate`` copies a timeline for a trial.
Each handler is argument parsing plus one SDK call; the logic lives in astrid.sdk.timeline_*.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import shlex
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from astrid.core.cli.domain_output import cli_print as print
from astrid.pack_api import print_result
from astrid.packs.timeline.cli_common import (
    VerbError,
    clips_changed,
    draft_name,
    guard,
    need_project,
    working_banner,
    working_copy,
    working_copy_view,
)
from astrid.sdk.timeline._pending import migrate


def _valid_replay_flight(state: Mapping[str, Any], scope: Mapping[str, str], outbox) -> bool:
    """Check that discard can retain a complete, exact retry without editing its flight."""
    from astrid.sdk.timeline._common import TimelineEditError

    flight = state.get("flight")
    if not isinstance(flight, Mapping):
        return False
    try:
        key, raw_body = flight["key"], flight["body"]
        body = json.loads(raw_body)
        if not isinstance(key, str) or not key or not isinstance(raw_body, str) or not isinstance(body, dict):
            return False
        if json.dumps(body, separators=(",", ":"), allow_nan=False) != raw_body:
            return False
        from astrid.sdk.timeline.sync import TimelineSession, _flight_kind

        kind = _flight_kind(flight)
        if kind == "assembly-admission":
            target = body["spec"]["runtime_dependencies"]["publication"]["admitted_target"]
            return (
                body["project"] == scope["project_id"]
                and target["project_id"] == scope["project_id"]
                and target["timeline_id"] == scope["timeline_id"]
                and target["base_revision_id"] == state["base"]["revision_id"]
                and target["base_publication_id"] == state["base"]["publication_id"]
            )
        session = TimelineSession(
            None, outbox,
            {"realm_id": scope["realm_id"], "actor_id": scope["actor_id"]},
            scope["project_id"], scope["timeline_id"],
        )
        session._flight_body(state, flight, None, body.get("dry_run", False))
        return True
    except (KeyError, TypeError, ValueError, TimelineEditError):
        return False


def _connected_outbox(parsed: argparse.Namespace, project_id: str, timeline_id: str):
    """Return this authenticated session's persisted outbox, without creating one."""
    client = getattr(parsed, "client", None)
    try:
        transport = client._remote._transport
        handshake = transport._last_handshake or {}
        identity = {"realm_id": handshake.get("realm_id"), "actor_id": handshake.get("actor_id")}
        if not all(isinstance(value, str) and value for value in identity.values()):
            return None, None, None
        from astrid.sdk.storage_root import resolve_runtime_data_root
        from astrid.sdk.timeline.outbox import Outbox, request_bytes

        scope = {**identity, "project_id": project_id, "timeline_id": timeline_id}
        name = hashlib.sha256(request_bytes(scope)).hexdigest() + ".json"
        path = resolve_runtime_data_root() / "timeline-outbox" / name
        if not path.is_file():
            return None, None, scope
        outbox = Outbox(path)
        try:
            with outbox.locked():
                state = outbox.read()
        except (OSError, ValueError, TypeError):
            return outbox, {"status": "invalid"}, scope
        if not isinstance(state, dict) or state.get("scope") != scope:
            return outbox, {"status": "invalid"}, scope
        pending, rejected = state.get("pending"), state.get("rejected")
        if not isinstance(pending, list) or (rejected is not None and (
            not isinstance(rejected, Mapping) or not isinstance(rejected.get("commands"), list)
        )):
            return outbox, {"status": "invalid"}, scope
        pending_changes = state.get("pending_changes", {})
        if not isinstance(pending_changes, Mapping):
            return outbox, {"status": "invalid"}, scope
        flight = state.get("flight")
        if flight is not None:
            if not _valid_replay_flight(state, scope, outbox):
                return outbox, {"status": "invalid"}, scope
            count = flight.get("count") if isinstance(flight, Mapping) else None
            status = {
                "status": "in_flight",
                "outcome": "unknown",
                "key": flight.get("key") if isinstance(flight, Mapping) else None,
                "command_count": count,
            }
            if flight.get("kind") != "assembly-admission" and _is_dry_run_flight(flight):
                # A preview cannot land; `timelines discard` clears it.
                status["dry_run"] = True
        elif pending:
            status = {"status": "pending", "command_count": len(pending)}
        elif rejected:
            failure = rejected.get("failure") if isinstance(rejected, Mapping) else None
            details = failure.get("details") if isinstance(failure, Mapping) else None
            known_conflict = isinstance(details, Mapping) and details.get("status") == "conflict"
            status = {"status": "conflict" if known_conflict else "rejected",
                      "command_count": len(rejected["commands"]),
                      **({"outcome": "not_applied", "failure": copy.deepcopy(failure)}
                         if known_conflict else {})}
        else:
            status = {"status": "clear"}
        status["pending_changes"] = sum(
            isinstance(record, Mapping) and record.get("state") == "pending"
            for record in pending_changes.values()
        )
        if rejected and status["status"] != "rejected":
            status["rejected_command_count"] = len(rejected["commands"])
        return outbox, status, scope
    except (AttributeError, OSError, ValueError, TypeError):
        return None, None, None


def _is_dry_run_flight(flight) -> bool:
    """True when the stored request body is a dry run (``"dry_run": true``)."""
    try:
        body = json.loads(flight["body"])
    except (KeyError, TypeError, ValueError):
        return False
    return isinstance(body, dict) and body.get("dry_run") is True


def _discard_recoverable_outbox(outbox, expected_scope, *, return_kept_count=False):
    """Clear recoverable intent while retaining an unknown request's exact retry data."""
    if outbox is None:
        return "unavailable"
    with outbox.locked():
        try:
            state = outbox.read()
        except (OSError, ValueError, TypeError):
            return "invalid"
        if not isinstance(state, dict) or state.get("scope") != expected_scope:
            return "invalid"
        migrated = migrate(state)
        pending_changes = state.get("pending_changes", {})
        if not isinstance(pending_changes, Mapping):
            return "invalid"
        kept_count = len(pending_changes)
        flight = state.get("flight")
        pending = state.get("pending")
        if not isinstance(pending, list):
            return "invalid"
        if flight is not None:
            if not _valid_replay_flight(state, expected_scope, outbox):
                return "invalid"
            # Another actor's stamped flight (and the suffix queued behind it)
            # is never discarded here; the refusal names the explicit adopt route.
            from astrid.sdk.timeline.sync import _ADOPT_DISCARD, _claim_flight, _claim_pending

            _claim_flight(state, route=_ADOPT_DISCARD)
            # The unsent suffix queued behind the flight may be another live process's commands.
            _claim_pending(state, route=_ADOPT_DISCARD)
            kind = flight.get("kind") if isinstance(flight, Mapping) else None
            if kind != "assembly-admission" and _is_dry_run_flight(flight):
                # A preview cannot land: the Runtime keeps nothing for it, so
                # there is no outcome to confirm. Clear it like unsent intent,
                # keeping acknowledged keys and saved pending records.
                from astrid.sdk.timeline.sync import _release_preview

                _release_preview(state, flight)
                state["pending"] = []
                for key in ("commit_options", "evaluation", "rationale", "group_id",
                            "media_input", "media_imports", "rejected"):
                    state.pop(key, None)
                outbox.write(state)
                return ("cleared_preview", kept_count) if return_kept_count else "cleared_preview"
            # Assembly admission has no command prefix; its immutable body and key live in flight.
            if kind == "assembly-admission":
                state["pending"] = []
            else:
                state["pending"] = pending[:flight["count"]]
            # Keep current-flight metadata and prior acknowledged keys; only rejected
            # work and the unsent suffix are safe to discard.
            changed = migrated or bool(state.get("rejected")) or len(state["pending"]) != len(pending)
            # A conflict was migrated above. Refused/invalid rejections retain
            # their historical discard behavior.
            if state.get("rejected"):
                state.pop("rejected", None)
            if changed:
                outbox.write(state)
            return ("in_flight", kept_count) if return_kept_count else "in_flight"
        # Queued commands of another live process (no flight covers them) are not discarded here.
        from astrid.sdk.timeline.sync import _ADOPT_DISCARD, _claim_pending

        _claim_pending(state, route=_ADOPT_DISCARD)
        changed = bool(pending or state.get("rejected") or state.get("conflict") or migrated)
        state["pending"] = []
        for key in ("conflict", "commit_options", "evaluation", "rationale", "media_input", "rejected"):
            state.pop(key, None)
        if changed:
            outbox.write(state)
        result = "cleared" if changed else "clear"
        return (result, kept_count) if return_kept_count else result


def _cmd_lint(parsed: argparse.Namespace) -> int:
    """Every registered check (built-in and pack) over every picture cut, from timeline data (no capture)."""
    from astrid.packs.timeline.cli_lint_header import print_broken_header

    print_broken_header("check")  # a check that could not load is named first, never silently absent
    from astrid.core.timeline.cuts import find_cut
    from astrid.pack_api import bundle_fps, occurrences_from_bundle, picture_cuts
    from astrid.packs.rendering.actions.timeline_visualize.layers.base import check_help
    from astrid.packs.rendering.actions.timeline_visualize.motion import model
    from astrid.packs.rendering.actions.timeline_visualize.motion.conditions import run_checks
    from astrid.packs.rendering.actions.timeline_visualize.motion.rules import resolve_rules

    try:
        rules = resolve_rules(getattr(parsed, "rules", None), search=not getattr(parsed, "no_rules", False))
    except (OSError, ValueError) as exc:
        print(f"error validation_error: {exc}", file=sys.stderr)
        return 2
    if getattr(parsed, "list_checks", False):
        print(check_help(rules))
        return 0
    opener = getattr(parsed.client.timelines, "open_bundle", None)
    if not callable(opener):
        print("error unavailable: this client cannot open a timeline bundle", file=sys.stderr)
        return 1
    opened = opener(parsed.project, parsed.ref, revision_id=getattr(parsed, "revision_id", None))
    if not opened.ok or not isinstance(opened.data, Mapping):
        return print_result(opened, as_json=parsed.json)
    bundle = opened.data["bundle"]
    working = None
    if parsed.ref and not getattr(parsed, "published", False) and not getattr(parsed, "revision_id", None):
        working = working_copy_view(parsed)
    if working is not None:
        bundle = working["bundle"]
    fps = bundle_fps(bundle)
    occurrences = occurrences_from_bundle(bundle)
    all_cuts = picture_cuts(occurrences, fps=fps)
    cuts = all_cuts
    try:
        if getattr(parsed, "cut", None):
            cuts = [find_cut(all_cuts, parsed.cut)]
        elif getattr(parsed, "range", None):
            from astrid.sdk.timeline_cuts import _parse_range

            low, high = _parse_range(parsed.range)
            cuts = [cut for cut in all_cuts if cut["end"] > low and cut["start"] < high]
        beats = json.loads(_read_beats(parsed.beats)) if getattr(parsed, "beats", None) else None
    except (OSError, ValueError) as exc:
        print(f"error validation_error: {exc}", file=sys.stderr)
        return 2
    elements = model.elements_from_occurrences(occurrences)
    track_order = next((o.get("track_order") for o in occurrences if o.get("track_order")), [])
    params = dict((rules or {}).get("params") or {})
    if getattr(parsed, "min_text_px", None) is not None:
        params["min_text_px"] = float(parsed.min_text_px)
    results, timeline_findings = run_checks(
        cuts, elements, fps, track_order=track_order, beats=beats, params=params,
        severity=(rules or {}).get("severity"), disable=(rules or {}).get("disable") or (), all_cuts=all_cuts,
    )
    if parsed.json:
        rows = [{**f.as_dict(), "cut_start": cut["start"], "cut_end": cut["end"]}
                for cut, findings in results for f in findings]
        rows += [f.as_dict() for f in timeline_findings]
        print(json.dumps({"ok": True, "data": {"timeline_id": opened.data.get("timeline_id"),
                                                "revision_id": opened.data.get("revision_id"),
                                                "working_copy": working is not None,
                                                "rules": (rules or {}).get("path"), "findings": rows},
                          "error": None}, indent=2))
        return 0
    counts: dict[str, int] = {}
    info: dict[str, int] = {}
    if rules:
        effective = ", ".join(f"{k}={v:g}" for k, v in sorted(rules["params"].items()))
        severities = ", ".join(f"{k}={v}" for k, v in sorted(rules["severity"].items()))
        rules_line = (f"rules: {rules['path']} ({effective or 'no thresholds'}"
                      + (f"; severity {severities}" if severities else "") + ")")
    else:
        rules_line = ("rules: built-in defaults (no astrid-lint.toml in this folder or its parents; "
                      "--rules FILE to name one; --list-checks for the keys)")
    lines = [
        f"Timeline {opened.data.get('timeline_id')} · {len(results)} cut(s) · revision {opened.data.get('revision_id')}",
        rules_line,
    ]
    if working is not None:
        lines.insert(0, working_banner(working))
    rank = {"error": 0, "warn": 1, "info": 2}
    from astrid.sdk.timeline_address import cut_ids_by_ordinal, name_things, ordinals_to_ids
    from astrid.sdk.timeline_checkout import Checkout

    named = Checkout(copy.deepcopy(dict(bundle)))
    ordinals = cut_ids_by_ordinal(named)
    # With a working copy, lint shows what is NEW since your checkout; --all shows everything.
    known: set[str] = set()
    if working is not None and not parsed.all:
        base_bundle = opened.data["bundle"]
        base_occurrences = occurrences_from_bundle(base_bundle)
        base_cuts = picture_cuts(base_occurrences, fps=fps)
        base_results, base_timeline = run_checks(
            base_cuts, model.elements_from_occurrences(base_occurrences), fps, track_order=track_order, beats=beats,
            params=params, severity=(rules or {}).get("severity"), disable=(rules or {}).get("disable") or (),
            all_cuts=base_cuts,
        )
        known = {f.line(c["start"]) for c, fs in base_results for f in fs} | {f.line(None) for f in base_timeline}
    already = 0
    only = {t.strip().upper() for t in str(getattr(parsed, "only", None) or "").split(",") if t.strip()}
    seen_now: list[str] = []

    def emit(finding, start=None, end=None) -> None:
        nonlocal already
        if only and finding.code.upper() not in only:
            return
        text = finding.line(start)
        seen_now.append(text)
        if text in known:
            already += 1
            return
        bucket = info if finding.severity == "info" else counts
        bucket[finding.code] = bucket.get(finding.code, 0) + 1
        if finding.severity != "info" or parsed.all:
            prefix = "ERROR " if finding.severity == "error" else ""
            shown = name_things(text, named, start, end) if start is not None and end is not None else text
            lines.append(prefix + ordinals_to_ids(shown, named, ordinals))

    for finding in sorted(timeline_findings, key=lambda f: rank.get(f.severity, 3)):
        emit(finding)
    from astrid.packs.rendering.actions.timeline_visualize.layers.base import (
        checks as registered_checks,
    )

    ran = sorted(name for name in registered_checks() if name not in set((rules or {}).get("disable") or ())
                 and "frames" not in registered_checks()[name].needs)
    lines.append(f"checks run: {', '.join(ran)} (a check with no line passed or is off: see --list-checks)")
    for cut, findings in results:
        for finding in findings:
            emit(finding, cut["start"], cut["end"])
    summary = ", ".join(f"{code} {n}" for code, n in sorted(counts.items(), key=lambda item: -item[1])) or "none"
    if working is not None and not parsed.all:
        from collections import Counter

        from astrid.sdk.timeline_checkout import _lint_key

        now_keys = Counter(_lint_key(t) for t in seen_now)
        resolved = []
        for text in sorted(known):
            if only and text.split(" ", 1)[0].upper() not in only:
                continue
            if now_keys[_lint_key(text)] > 0:
                now_keys[_lint_key(text)] -= 1
            else:
                resolved.append(text)
        lines.append(f"(new since your checkout only; {already} finding(s) were already in the published version: --all shows everything)")
        if resolved:
            lines.append(f"resolved since checkout: {len(resolved)} — " + "; ".join(
                ordinals_to_ids(r, named, ordinals)[:70] for r in resolved[:3]) + (" …" if len(resolved) > 3 else ""))
    lines.append(f"findings: {summary}" + (
        f"; info hidden ({', '.join(f'{c} {n}' for c, n in sorted(info.items()))}; --all shows them)" if info and not parsed.all else ""))
    project = str(parsed.project or "<project>")
    lines.append("see one: " + shlex.join(["python3", "-m", "astrid", "timelines", "visualize", str(parsed.ref), "--project", project,
                                           "--cut", "N"])
                 + "   ·   machine-applicable fixes: --json")
    print("\n".join(lines))
    errors = sum(1 for _cut, fs in results for f in fs if f.severity == "error") + sum(
        1 for f in timeline_findings if f.severity == "error")
    return 1 if errors and getattr(parsed, "strict", False) else 0


def _read_beats(path: str) -> str:
    """A cue's beats.json reduced to what the sync layer and lint read (cue seconds)."""
    data = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    if isinstance(data, list):
        data = {"beats": data}
    if not isinstance(data, Mapping):
        raise ValueError("expected a beats.json object with beats/downbeats/hits")
    compact = {
        "beats": [round(float(t), 4) for t in data.get("beats") or [] if isinstance(t, (int, float))],
        "downbeats": [round(float(t), 4) for t in data.get("downbeats") or [] if isinstance(t, (int, float))],
        "hits": [
            {"t": round(float(hit["t"]), 4), "kind": str(hit.get("kind") or "hit")}
            for hit in data.get("hits") or [] if isinstance(hit, Mapping) and isinstance(hit.get("t"), (int, float))
        ],
    }
    return json.dumps(compact, separators=(",", ":"))


def _timeline_args(subparser: argparse.ArgumentParser, *, required_timeline: bool = True, project_required: bool = True) -> None:
    from astrid.core.cli.domain_timelines import _add_project_arg

    if required_timeline:
        subparser.add_argument("ref", help="Timeline UUID, ULID, or slug.")
    else:
        subparser.add_argument("ref", nargs="?", default=None, help="Timeline UUID, ULID, or slug (or use --file).")
    _add_project_arg(subparser, required=project_required)
    subparser.add_argument("--draft", default=None, help="Working copy name (default: current working copy).")


def _configure_transcripts_sync(subparser: argparse.ArgumentParser) -> None:
    from astrid.core.cli.domain_timelines import _add_project_arg

    subparser.add_argument("ref", help="Timeline UUID, ULID, or slug.")
    _add_project_arg(subparser, required=True)
    subparser.add_argument("--dry-run", action="store_true", help="Print create/update/unchanged and skips without writing documents.")
    subparser.set_defaults(handler=_cmd_transcripts_sync)


@guard(2)
def _cmd_transcripts_import(parsed: argparse.Namespace) -> int:
    from astrid.sdk.media_ids import media_id_text, resolve_media_id
    from astrid.sdk.media_transcript import import_transcript_words

    if bool(parsed.file) == bool(parsed.from_run):
        raise ValueError("provide exactly one words file or --from-run")
    project = need_project(parsed)
    media_id = resolve_media_id(parsed.client, project, parsed.media_id)
    if parsed.from_run:
        from astrid.sdk.transcript_run import import_transcription_run
        status = import_transcription_run(parsed.client, project, media_id, parsed.from_run,
                                          replace=parsed.replace, expected_version=parsed.expected_version)
        print(f"{status} transcript for {media_id} from run {parsed.from_run}")
        return 0
    payload = json.loads(parsed.file.expanduser().read_text(encoding="utf-8"))
    words = payload.get("words") if isinstance(payload, Mapping) else payload
    if not isinstance(words, list):
        raise ValueError("words file must be a list or an object containing a words list")
    if isinstance(payload, Mapping):
        if media_id_text(payload.get("media_id", media_id)) != media_id:
            raise ValueError("words file media_id does not match the requested media id")
        if payload.get("source_id", parsed.source) != parsed.source:
            raise ValueError("words file source_id does not match the requested source id")
    segment_id = payload.get("segment_id", parsed.segment) if isinstance(payload, Mapping) else parsed.segment
    text = payload.get("text", parsed.text) if isinstance(payload, Mapping) else parsed.text
    status = import_transcript_words(
        parsed.client, project, media_id, words,
        segment_id=str(segment_id), text=text,
        source=parsed.source, replace=parsed.replace, expected_version=parsed.expected_version,
    )
    print(f"{status} transcript for {media_id} ({parsed.source})")
    return 0


@guard(2)
def _cmd_transcripts_run(parsed: argparse.Namespace) -> int:
    import hashlib
    import tempfile

    from astrid.sdk.generation import generate
    from astrid.sdk.media_handles import resolve_media_handle
    from astrid.sdk.transcript_run import import_transcription_run

    project = need_project(parsed)
    descriptor, _ = resolve_media_handle(parsed.client, project, parsed.media_id)
    digest = descriptor["digest"]
    raw = parsed.client.media.read_bytes(digest)
    if "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("media bytes do not match their digest")
    with tempfile.TemporaryDirectory(prefix="astrid-transcription-") as tmp:
        path = Path(tmp) / descriptor["filename"]
        path.write_bytes(raw)
        options = {name: getattr(parsed, name) for name in ("placement", "engine", "execution", "align", "recovery_path")
                   if getattr(parsed, name, None) is not None}
        dry_run = bool(getattr(parsed, "dry_run", False))
        result = generate.audio(entry="transcription", mode="transcribe", audio_ref=str(path),
                                project=project, client=parsed.client, consent=tuple(parsed.consent),
                                dry_run=dry_run, **options)
    if getattr(result, "ok", True) is False:
        raise ValueError(f"transcription failed: {getattr(result, 'error', None)}")
    from astrid.sdk.transcript_run import transcription_run_id

    value = result.to_dict() if hasattr(result, "to_dict") else result
    if dry_run:
        # Staged input, compile and the invocation preflight ran; nothing was admitted or imported.
        print(json.dumps(value, indent=2, sort_keys=True, default=str))
        return 0
    run_id = transcription_run_id(parsed.client, value)
    status = import_transcription_run(parsed.client, project, digest, run_id,
                                      replace=parsed.replace, expected_version=parsed.expected_version)
    print(f"{status} transcript for {digest} from run {run_id}")
    return 0


@guard(2)
def _cmd_transcripts_refresh(parsed: argparse.Namespace) -> int:
    """Status of every audio media (parent and child timelines), missing transcripts run on request,
    an explicit transcript choice recorded in transcriptReferences, and what a refresh cannot fix."""
    from astrid.sdk.media_ids import media_id_text
    from astrid.sdk.timeline import words as W
    from astrid.sdk.timeline_checkout import Checkout
    from astrid.sdk.timeline_transcript_refresh import (
        AssetResolutionError,
        cut_words,
        inventory,
        record_choice,
        resolve_asset_ids,
        stale_anchors,
    )
    from astrid.core.timeline.bundle import TimelineBundleValidationError, validate_timeline_bundle

    project = need_project(parsed)
    if parsed.run_missing and not parsed.placement:
        raise VerbError("--run-missing runs transcription on a GPU: name where with --placement (e.g. --placement runpod)", 2)
    if parsed.use_source and parsed.use_document:
        raise VerbError("choose one of --use-source and --use-document", 2)
    if parsed.placement and not parsed.run_missing:
        print("note: --placement applies only with --run-missing")
    draft, _existed = working_copy(parsed, create=False)
    tl = draft if draft is not None else Checkout.open(project, parsed.ref, client=parsed.client)
    if parsed.shot is not None and str(parsed.shot) not in (tl.bundle.get("shots") or {}):
        raise VerbError(f"no shot {parsed.shot!r} in timeline {parsed.ref!r}", 2)
    # --use-source S may name a source outside the default order: load it too.
    load_sources = list(dict.fromkeys([*W.default_source_order(), *([parsed.use_source] if parsed.use_source else [])]))
    issues: list[str] = []
    transcripts = W.load_timeline_transcripts(parsed.client, project, tl.bundle, sources=load_sources, issues=issues)
    rows = inventory(tl.bundle, transcripts, shot=parsed.shot)
    print(f"{len(rows)} audio media in {parsed.ref}" + (f" (shot {parsed.shot})" if parsed.shot else "") + ":")
    for row in rows:
        where = ", ".join(row["holders"])
        detail = f"document v{row['version']}" if row["version"] is not None else "no document"
        print(f"  {media_id_text(row['media_id'])}  {row['status']:<28}  {detail}  "
              f"[{', '.join(row['clips'])}]  in {where}" + ("  (pinned)" if row["pinned"] else ""))
    missing = [row for row in rows if row["status"] == "missing"]
    if parsed.run_missing:
        for row in missing:
            command = ["timelines", "transcripts", "run", row["media_id"], "--project", project,
                       "--placement", parsed.placement]
            if parsed.dry_run:
                print(f"  would run: astrid {' '.join(command)}")
                continue
            ns = argparse.Namespace(client=parsed.client, project=project, media_id=row["media_id"],
                                    placement=parsed.placement, engine=None, execution=None, align=None,
                                    consent=[], recovery_path=None, replace=False, expected_version=None)
            status = _cmd_transcripts_run(ns)
            print(f"  ran {media_id_text(row['media_id'])}: {'ok' if status == 0 else f'failed (exit {status})'}")
        if not parsed.dry_run and missing:
            issues = []
            transcripts = W.load_timeline_transcripts(parsed.client, project, tl.bundle,
                                                      sources=load_sources, issues=issues)
            rows = inventory(tl.bundle, transcripts, shot=parsed.shot)
    elif missing:
        print(f"  {len(missing)} missing: --run-missing --placement P runs them (GPU work)")
    for note in W.pin_notes(tl.bundle, transcripts):
        print(f"pin: {note}")
    for issue in issues:
        print(f"pin problem: {issue}", file=sys.stderr)
    for item in stale_anchors(tl.bundle, transcripts):
        print(f"anchor {item['clip_id']}.{item['field']}: {item['reason']} "
              f"(pinned v{item['pinned_version']}, now {item['current_version'] if item['current_version'] is not None else 'absent'})")
    for cut in cut_words(tl.bundle, transcripts, shot=parsed.shot):
        span = f"{cut['word_start']:.3f}–{cut['word_end']:.3f}s"
        print(f"cut {cut['edge']} at {cut['point']:.3f}s splits \"{cut['text']}\" ({span}) "
              f"in clip {cut['clip_id']} [{cut['holder']}]")
    # Only an explicit choice is recorded; the default pick is never turned into a permanent pin.
    choice_source, choice_document = parsed.use_source, parsed.use_document
    if choice_source is None and choice_document is None:
        print("no transcript choice recorded (pass --use-source S or --use-document D to pin one)")
        return 0
    planned = []
    for row in rows:
        if row["status"] == "missing" and choice_source is not None:
            continue
        docs = transcripts.get(row["media_id"]) or {}
        target = None
        if choice_source is not None:
            target = docs.get(choice_source)
        else:
            target = next((doc for doc in docs.values() if doc.get("document_id") == choice_document), None)
        if target is None:
            if choice_source is not None:
                print(f"  {media_id_text(row['media_id'])}: nothing recorded (no stored {choice_source} transcript for this media)")
            continue
        if target.get("document_id") in W.transcript_references(tl.bundle):
            continue  # already pinned to this document
        planned.append((row["media_id"], docs, target))
    if parsed.dry_run:
        for media, docs, target in planned:
            source = next(name for name, doc in docs.items() if doc is target)
            print(f"  would record: {media} -> {source} ({target['document_id']})")
        print("dry run: nothing recorded")
        return 0
    if not planned:
        print("nothing to record: the chosen transcripts are already pinned")
        return 0
    def record_all(bundle: dict[str, Any]) -> None:
        for media, docs, target in planned:
            source = next(name for name, doc in docs.items() if doc is target)
            media_ids = {doc.get("document_id") for doc in docs.values() if doc.get("document_id")}
            envelope = record_choice(bundle, media, media_ids, target["document_id"], source, assets[media])
            validate_timeline_bundle(envelope)

    # Everything is resolved and validated on a copy first: any refusal leaves no working copy and saves nothing.
    assets = {}
    try:
        for media, _docs, _target in planned:
            assets[media] = resolve_asset_ids(tl.bundle, media)
            if not assets[media]:
                raise AssetResolutionError(f"no asset in the project registry has media {media_id_text(media)}; "
                                           "the editor needs an assetId to open the project")
        record_all(copy.deepcopy(tl.bundle))
    except AssetResolutionError as exc:
        raise VerbError(f"cannot record a transcript choice: {exc}; nothing was saved", 2) from exc
    except TimelineBundleValidationError as exc:
        raise VerbError(f"refusing to save: the timeline bundle would not open in the editor "
                        f"({exc.pointer}: {exc.message}); nothing was saved", 2) from exc
    working, _existed = working_copy(parsed, create=True)
    try:
        record_all(working.bundle)
    except (AssetResolutionError, TimelineBundleValidationError) as exc:
        raise VerbError(f"refusing to save: {exc}; nothing was saved", 2) from exc
    for media, docs, target in planned:
        source = next(name for name, doc in docs.items() if doc is target)
        print(f"recorded {media} -> {source} in transcriptReferences")
    working.save(quiet=True)
    print("recorded in the working copy (publish to keep it)")
    return 0


@guard(2)
def _cmd_transcripts_sync(parsed: argparse.Namespace) -> int:
    from astrid.sdk.timeline_checkout import Checkout
    from astrid.sdk.timeline_transcripts import sync_narration_transcripts

    print("note: `timelines transcripts refresh` replaces sync (it also shows what is missing); sync still works",
          file=sys.stderr)

    tl = Checkout.open(need_project(parsed), parsed.ref, client=parsed.client)
    report = sync_narration_transcripts(tl, parsed.client, str(tl.bundle["project_id"]), dry_run=parsed.dry_run)
    print(f"{'dry run: ' if parsed.dry_run else ''}{len(report)} narration transcript item(s)")
    for item in report:
        print(f"  {item['status']}: {item['label']}" + (f" ({item['reason']})" if item.get("reason") else ""))
    return 0


def _show_projected(parsed: argparse.Namespace, tl: Any, source_range: tuple[float, float] | None) -> int:
    """``transcripts show --timeline``: the shared projection over every placement of the timeline."""
    from astrid.sdk.timeline.words import (
        default_source_order,
        load_timeline_transcripts,
        project_words,
    )

    project = need_project(parsed)
    # Default: the Whisper transcript (what this command has always shown), and a transcriptReferences
    # pin wins for its media. An explicit --source S shows S and ignores pins.
    source_choice = [parsed.source] if parsed.source else [default_source_order()[0]]
    issues: list[str] = []
    transcripts = load_timeline_transcripts(parsed.client, project, tl.bundle, sources=source_choice,
                                            any_media=True, issues=issues)
    for issue in issues:
        print(f"pin problem: {issue}", file=sys.stderr)
    rows = project_words(tl.bundle, transcripts, "parent", sources=source_choice, media="any",
                         references=set() if parsed.source else None)
    media = parsed.media_id
    if parsed.clip:
        if not any(row["clip_id"] == parsed.clip for row in rows) and not any(
                clip.id == parsed.clip for clip in tl.clips()):
            raise VerbError(f"clip {parsed.clip!r} does not exist in timeline {parsed.timeline!r}")
        rows = [row for row in rows if row["clip_id"] == parsed.clip]
        clip_media = {row["media_id"] for row in rows if row.get("media_id")}
        if media is None and len(clip_media) > 1:
            raise VerbError(f"clip {parsed.clip!r} matches different media; provide MEDIA_ID to choose")
        if media is None:
            if not clip_media:
                raise VerbError(f"clip {parsed.clip!r} has no managed media digest")
            media = next(iter(clip_media))
    if media is not None:
        if not transcripts.get(media):
            raise VerbError(f"no transcript for {media} ({parsed.source or 'any source'})")
        rows = [row for row in rows if row.get("media_id") == media]
    if source_range is not None:
        rows = [row for row in rows if not (row["source_end"] <= source_range[0] or row["source_start"] >= source_range[1])]
    if parsed.json:
        print(json.dumps([{key: row.get(key) for key in (
            "address", "word_id", "text", "media_id", "source", "version", "clip_id", "shot_id", "occurrence",
            "timeline_start", "timeline_end", "source_start", "source_end")} for row in rows],
            ensure_ascii=False, indent=2))
    else:
        for row in rows:
            print(f"source {row['source_start']:.3f}–{row['source_end']:.3f}s  {row['text']}  "
                  f"timeline {row['timeline_start']:.3f}–{row['timeline_end']:.3f}s [{row['clip_id']}]")
    return 0


@guard(2)
def _cmd_transcripts_show(parsed: argparse.Namespace) -> int:
    from astrid.sdk.media_transcript import read_transcript
    from astrid.sdk.timeline_transcript_show import map_transcript_words
    from astrid.sdk.whisper_transcript import whisper_source_id

    source_range = None
    if parsed.source_range:
        try:
            left, right = parsed.source_range.split("..", 1)
            source_range = (float(left), float(right))
        except (ValueError, TypeError) as exc:
            raise VerbError("--range must be START..END in source-media seconds") from exc
        if source_range[0] < 0 or source_range[1] <= source_range[0]:
            raise VerbError("--range must be a non-empty nonnegative source-media interval")
    if parsed.clip and not parsed.timeline:
        raise VerbError("--clip requires --timeline")
    if not parsed.media_id and not parsed.clip:
        raise VerbError("provide MEDIA_ID or select a timeline --clip")
    clips = []
    resolved_media_id = parsed.media_id
    if parsed.timeline:
        from astrid.sdk.timeline_checkout import Checkout

        tl = Checkout.open(need_project(parsed), parsed.timeline, client=parsed.client)
        if isinstance(tl.bundle.get("placements"), list) and isinstance(tl.bundle.get("shots"), Mapping):
            return _show_projected(parsed, tl, source_range)
        # A bare working handle without a placement table: map each clip occurrence directly.
        from astrid.sdk.timeline.doc import _row_start

        # Checkout.clips() exposes one handle per placement but its legacy
        # handle resolves start through the first placement of a shot. Enumerate
        # placements explicitly so repeated shots keep their own clocks.
        seen = set()
        placements = tl.bundle.get("placements")
        for clip in tl.clips():
            identity = (clip.shot_id, clip.id)
            if identity in seen:
                continue
            seen.add(identity)
            if parsed.clip and clip.id != parsed.clip:
                continue
            if clip.shot_id in ("", "parent"):
                holder = tl.bundle.get("parent") or {}
            else:
                shot = (tl.bundle.get("shots") or {}).get(clip.shot_id) or {}
                holder = shot.get("internal_timeline") or {}
            registry = holder.get("registry") or (holder.get("config") or {}).get("registry") or {}
            assets = registry.get("assets") or {}
            asset = assets.get(clip.asset) if clip.asset else None
            clip_media_id = (asset.get("media_id") or asset.get("content_sha256")) if isinstance(asset, Mapping) else None
            if (parsed.clip and parsed.media_id is None and resolved_media_id is not None
                    and isinstance(clip_media_id, str) and clip_media_id != resolved_media_id):
                raise VerbError(f"clip {parsed.clip!r} matches different media; provide MEDIA_ID to choose")
            if resolved_media_id and clip_media_id != resolved_media_id:
                continue
            if parsed.clip and not isinstance(clip_media_id, str):
                raise VerbError(f"clip {clip.id!r} has no managed media digest")
            if resolved_media_id is None and isinstance(clip_media_id, str):
                resolved_media_id = clip_media_id
            raw = clip.data
            source_in, speed = float(raw.get("from") or 0), float(raw.get("speed") or 1)
            raw_to = raw.get("to")
            duration_end = source_in + clip.duration * speed
            source_out = min(float(raw_to), duration_end) if raw_to is not None else duration_end
            if clip.shot_id in ("", "parent") or not isinstance(placements, list):
                clips.append({"clip_id": clip.id, "source_start": source_in,
                              "source_end": source_out,
                              "timeline_start": clip.start, "speed": speed})
            else:
                for row in placements:
                    if row.get("shot_id") != clip.shot_id:
                        continue
                    # A shot occurrence can be shorter than its internal clip.
                    # Only map the portion actually visible within that occurrence.
                    length = float(row.get("duration_ms") or 0) / 1000
                    visible_start = max(0.0, clip.at)
                    visible_end = min(length, clip.at + clip.duration)
                    if visible_end <= visible_start:
                        continue
                    clips.append({"clip_id": clip.id,
                                  "source_start": source_in + (visible_start - clip.at) * speed,
                                  "source_end": min(source_out, source_in + (visible_end - clip.at) * speed),
                                  "timeline_start": _row_start(row) / 1000 + visible_start,
                                  "speed": speed})
        if not clips:
            target = f"clip {parsed.clip!r}" if parsed.clip else "any clip"
            raise VerbError(f"{target} does not use media {resolved_media_id or parsed.media_id} in timeline {parsed.timeline!r}")
    assert resolved_media_id is not None
    source = parsed.source or whisper_source_id("large-v3-turbo.pt")
    document = read_transcript(parsed.client, need_project(parsed), resolved_media_id, source)
    if document is None:
        raise VerbError(f"no transcript for {resolved_media_id} ({source})")
    content = document.get("content") if isinstance(document, Mapping) else None
    if not isinstance(content, Mapping):
        raise VerbError("transcript document has no content")
    rows = map_transcript_words(content, source_range=source_range, clips=clips)
    if parsed.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            line = f"source {row['source_start']:.3f}–{row['source_end']:.3f}s  {row.get('text', '')}"
            if "timeline_start" in row:
                line += f"  timeline {row['timeline_start']:.3f}–{row['timeline_end']:.3f}s [{row['clip_id']}]"
            print(line)
    return 0


def _configure_lint(subparser: argparse.ArgumentParser) -> None:
    from astrid.core.cli.domain_timelines import _add_json_flag, _add_project_arg

    subparser.description = (
        "Run every registered check (built-in and pack-provided) over every picture cut, from timeline data "
        "alone (about a second, no capture): faces covered, text off-frame/outside title-safe/too small, layers "
        "covering each other, accents off their word, sfx off their visual, short/long cuts, holds, presenter "
        "share, VO level jumps. Thresholds come from astrid-lint.toml (or --rules). Each line names the fix; "
        "--json carries machine-applicable fixes."
    )
    _add_project_arg(subparser, required=False)
    subparser.add_argument("ref", nargs="?", default=None, help="Timeline UUID, ULID, or slug (default: the project's).")
    subparser.add_argument("--cut", default=None, help="Only this cut (number in timelines show, clip id, or @SECONDS).")
    subparser.add_argument("--range", dest="range", default=None, help="Only cuts overlapping START..END seconds.")
    subparser.add_argument("--revision-id", default=None, help="Lint a saved revision instead of the head.")
    subparser.add_argument("--beats", default=None, metavar="BEATS_JSON",
                           help="Override the beats the music clips carry (app.beats, written by the EDL builder) "
                                "with a cue's beats.json. Beats add accents 0.10–0.20 s off a music hit or downbeat.")
    subparser.add_argument("--min-text-px", dest="min_text_px", type=float, default=None,
                           help="Smallest acceptable text size in px at 1080p (default 32, or the rules file's).")
    subparser.add_argument("--rules", default=None, metavar="FILE",
                           help="Project rules (thresholds/severities) TOML; default: the nearest astrid-lint.toml "
                                "from the working directory upwards.")
    subparser.add_argument("--no-rules", dest="no_rules", action="store_true",
                           help="Ignore any astrid-lint.toml and use the checks' defaults.")
    subparser.add_argument("--list-checks", dest="list_checks", action="store_true",
                           help="List every registered check (built-in and pack), its threshold keys and defaults.")
    subparser.add_argument("--strict", action="store_true", help="Exit 1 when any finding has severity error.")
    subparser.add_argument("--all", action="store_true", help="Also print info lines (EDGE crops, BEAT near-misses).")
    subparser.add_argument("--only", default=None, metavar="TAGS", help="Only these findings, e.g. --only SAFE,FACE.")
    _add_json_flag(subparser, default=False)
    subparser.add_argument("--published", action="store_true",
                           help="Lint the published head, not the working copy (when one exists).")
    subparser.add_argument("--draft", default=None, help="Which working copy (default: the current one, last checked out).")
    subparser.set_defaults(handler=_cmd_lint)


@guard(2)
def _cmd_words(parsed: argparse.Namespace) -> int:
    from astrid.sdk.timeline_checkout import Checkout

    if parsed.file:
        if parsed.ref and not getattr(parsed, "word", None):  # `words --file F WORD`: no timeline to name
            parsed.word, parsed.ref = parsed.ref, None
        tl = Checkout.load(parsed.file)
    elif parsed.published:
        tl = Checkout.open(need_project(parsed), parsed.ref, client=parsed.client)
    else:
        tl, _existed = working_copy(parsed, create=True)
    if getattr(parsed, "word", None):
        return _print_word(tl, parsed)
    between = None
    if parsed.range:
        lo, hi = _parse_range(parsed.range)
        between = (tl.time(lo), tl.time(hi))
    words = tl.words(between=between)
    if parsed.find:
        needle = parsed.find.strip().lower()
        words = [w for w in words if needle in w.text.lower()]
    spans = sorted(((lo, hi if hi is not None else tl.duration, cid) for cid, (lo, hi) in tl._cut_spans().items()),
                   key=lambda row: row[0])
    cuts = tl.cuts if not spans else []  # a timeline without cut ids: its cuts by position
    for w in words:  # the cut ids the sheet and show print (c21), never positions
        cut = next((cid for lo, hi, cid in reversed(spans) if lo - 1e-6 <= w.start < hi - 1e-6), None) \
            or next((f"cut {c.n}" for c in cuts if c.start - 1e-6 <= w.start < c.end - 1e-6), "-")
        print(f"  {w.start:.3f}–{w.end:.3f}  {w.text}  [{w.id}]  {cut}")
    print(f'next: timelines edit {parsed.ref or "<timeline>"} --project {parsed.project or "<project>"} '
          f"--clip QUERY --at-word WORD")
    return 0


def _parse_range(value: str) -> tuple[str, str]:
    if "," in value:
        raise VerbError(f"--range {value!r}: one window here (a list of ranges works with show --as sheet)", 2)
    lo, sep, hi = value.partition("..")
    if not sep or not lo or not hi:
        raise VerbError("--range takes START..END (seconds or m:ss)", 2)
    return lo, hi


def _print_word(tl: Any, parsed: argparse.Namespace) -> int:
    """``timelines words TL Live``: the word's record, the clips anchored to it, and (--beats) the beats near it."""
    from astrid.core.timeline import moments as mo
    from astrid.sdk import timeline_intent as intent
    from astrid.sdk.timeline_address import AddressError, describe_target, resolve

    try:
        target = resolve(tl, parsed.word, prefer="time")
    except AddressError as exc:
        raise VerbError(str(exc), 2) from None
    print(describe_target(tl, target, timeline=str(parsed.ref), project=str(parsed.project)).split("\nnext:")[0])
    if target.kind == "word":
        word = target.word
        anchored = []
        for clip in tl.clips():
            for field, text in (("on", intent.on(clip.data)), ("until", intent.until(clip.data))):
                if not text:
                    continue
                try:
                    moment = mo.parse(text)
                except mo.MomentError:
                    continue
                base = moment.base if moment.kind in ("beat", "downbeat") else moment
                if base is None or base.kind != "word":
                    continue
                hits = mo.find_words(base, tl.words())
                if base.n is not None:
                    hits = hits[base.n - 1:base.n]
                if any(run[0].segment == word.segment and run[0].index <= word.index <= run[-1].index for run in hits):
                    anchored.append(f"{clip.address} {field} {text}")
        print("  anchored to it: " + (", ".join(anchored) if anchored else "nothing"))
    if getattr(parsed, "beats", False):
        from astrid.sdk.timeline_checkout import _MomentContext

        ctx = _MomentContext(tl, None)
        beats, downs = ctx.beats("beat"), set(round(b, 3) for b in ctx.beats("downbeat"))
        t = base = target.start
        if target.kind == "word":  # count exactly as the resolver does: from the word itself, not its frame
            try:
                base = mo.resolve(mo.parse(target.address), ctx)
            except mo.MomentError:
                pass
        near = 0.5 / tl.fps
        after = [b for b in beats if b > base + near]
        grids = sorted({intent.beats_label(c.data) for c in tl.clips(audio=True) if intent.beat_sources(c.data)} - {None})
        print(f"  beats near {t:.2f} s" + (f" (grid: {', '.join(grids)})" if grids else " (no music clip has a beat grid)") + ":")
        for b in [b for b in beats if t - 1.0 <= b <= t + 2.5]:
            n = after.index(b) + 1 if b in after else None
            label = f"beat {n} after {target.address}" if n else ("on it (its own frame)" if abs(b - base) <= near else "before it")
            print(f"    {b:7.3f} s  {'downbeat' if round(b, 3) in downs else 'beat':<8}  {label}")
    return 0


def _configure_words(subparser: argparse.ArgumentParser) -> None:
    _timeline_args(subparser, required_timeline=False, project_required=False)
    subparser.add_argument("word", nargs="?", default=None,
                           help='One word: its scoped form, time, cut, what is on screen and what is anchored to it '
                                '(Live, \'"Building" in v27\'); a word said more than once lists its scoped forms.')
    subparser.add_argument("--beats", action="store_true", help="With a word: the music beats near it, with their moments.")
    subparser.add_argument("--file", default=None, help="Read a local checkout file instead.")
    subparser.add_argument("--published", action="store_true", help="Read the published head, not the working copy.")
    subparser.add_argument("--find", default=None, help="Only words containing this text.")
    subparser.add_argument("--range", default=None, metavar="A..B", help="Only words between two times (seconds or m:ss).")
    subparser.set_defaults(handler=_cmd_words)


def _configure_lines(subparser: argparse.ArgumentParser) -> None:
    subparser.description = "The narration line by line: id, when it is spoken, the silence after it, its text and take."
    _timeline_args(subparser, project_required=False)
    subparser.add_argument("--published", action="store_true", help="Read the published head, not the working copy.")
    subparser.add_argument("--line", default=None, metavar="ID", help="One line in full: its text, take, span, gap, "
                                                                        "every word with its time, and the cuts it is under.")
    subparser.set_defaults(handler=_cmd_lines)


@guard(2)
def _cmd_lines(parsed: argparse.Namespace) -> int:
    from astrid.sdk.timeline_checkout import Checkout

    if parsed.published:
        tl = Checkout.open(need_project(parsed), parsed.ref, client=parsed.client)
    else:
        tl, _existed = working_copy(parsed, create=True)
    lines = tl.lines()
    if getattr(parsed, "line", None):
        return _print_line(tl, parsed)
    width = max([len(v.segment) for v in lines] + [4])
    print(f"{len(lines)} lines · film {tl.duration:.2f} s" + (" · working copy" if not parsed.published else " · published"))
    for v in lines:
        words = v.words
        start, end = (words[0].start, words[-1].end) if words else (v.clips[0].start, v.clips[-1].end)
        gap = v.gap_after
        text = v.text if len(v.text) <= 70 else v.text[:69] + "…"
        print(f"  {v.segment:<{width}}  {start:7.2f}–{end:7.2f} s  gap {('%.2f' % gap) if gap is not None else '  - '}  "
              f"take {v.clips[0].asset or '?':<12} \"{text}\"")
    print(f"next: timelines words {parsed.ref} --project {parsed.project} WORD   ·   "
          f"timelines edit {parsed.ref} --project {parsed.project} --line ID --take WAV --words WORDS.json")
    return 0


def _print_line(tl: Any, parsed: argparse.Namespace) -> int:
    """``lines TL --line w23c``: one narration line in full."""
    from astrid.sdk.timeline_address import _cut_at

    voice = tl.voice(parsed.line)
    words = voice.words
    start, end = (words[0].start, words[-1].end) if words else (voice.clips[0].start, voice.clips[-1].end)
    gap = voice.gap_after
    cuts = list(dict.fromkeys(c for c in (_cut_at(tl, w.start) for w in words) if c))
    print(f"{voice.segment} · {start:.3f}–{end:.3f} s · gap after {('%.2f s' % gap) if gap is not None else '-'} · "
          f"take {voice.clips[0].asset or '?'} · under {', '.join(cuts) or 'no cut'}")
    print(f'  "{voice.text}"')
    for w in words:
        print(f"  {w.start:8.3f}–{w.end:.3f}  {w.text:<16} [{w.id}]  {_cut_at(tl, w.start) or '-'}")
    print(f"next: timelines edit {parsed.ref} --project {parsed.project} --line {voice.segment} --take WAV --words WORDS.json"
          f"   ·   --gap-after {voice.segment}=SECONDS")
    return 0


@guard(1)
def _cmd_discard(parsed: argparse.Namespace) -> int:
    from astrid.sdk.timeline import store

    project_id, timeline_id, _head = store.resolve_ids(
        need_project(parsed), parsed.ref, client=parsed.client
    )
    outbox, session_status, scope = _connected_outbox(parsed, project_id, timeline_id)
    # A scope mismatch is not recoverable local intent: do not let discard
    # mutate an outbox that belongs to another realm, actor, project, or
    # timeline.  The status path reports it as invalid instead.
    confirm_outcome = None
    try:
        if session_status and session_status.get("status") == "invalid":
            discard_result = "invalid"
        else:
            if (outbox is not None and scope is not None and session_status
                    and session_status.get("status") == "in_flight"
                    and not session_status.get("dry_run")
                    and getattr(parsed, "client", None) is not None):
                from astrid.sdk.timeline.sync import TimelineSession

                confirm_session = TimelineSession(
                    parsed.client, outbox,
                    {"realm_id": scope["realm_id"], "actor_id": scope["actor_id"]},
                    project_id, timeline_id,
                )
                confirm_outcome = confirm_session.discard_in_flight(via="cli")
            discard_result = _discard_recoverable_outbox(outbox, scope, return_kept_count=True)
    except OSError as exc:
        raise VerbError(f"connected-session discard could not be confirmed: {exc}; check status before retrying") from exc
    discard_state, kept_count = discard_result if isinstance(discard_result, tuple) else (discard_result, 0)
    retained_flight = discard_state == "in_flight" or confirm_outcome == "in_flight"
    kept_count_known = discard_state not in {"invalid", "unavailable"}
    invalid_outbox = discard_state == "invalid" or confirm_outcome == "invalid" or bool(
        session_status and session_status.get("status") == "invalid"
    )
    cleared_preview = discard_state == "cleared_preview"
    cleared_session = discard_state in {"cleared", "cleared_preview"}
    tl, _ = working_copy(parsed, create=False)
    name = draft_name(parsed)
    if tl is None:
        print(f"no working copy \"{name}\" to discard")
        if cleared_preview:
            print("cleared an unanswered dry run: a preview commits nothing, so there was nothing to keep")
        if confirm_outcome == "committed":
            print("confirmed with the Runtime that the unknown request was committed; retained it for exact retry instead of discarding it")
        elif confirm_outcome == "not_committed":
            print("confirmed with the Runtime that the unknown request was not committed; discarded it")
        elif cleared_session:
            print("discarded recoverable connected-session commands")
        if retained_flight:
            print("connected-session request retained for exact retry: its commit outcome is unknown; discard did not undo it")
        elif invalid_outbox:
            print("connected-session outbox could not be verified and was left untouched")
        if kept_count_known:
            print(f"kept {kept_count} pending change(s)")
        print(f"next: timelines checkout {parsed.ref} --project {parsed.project}")
        return 0
    dropped = len(tl.edits().get("changes") or [])
    tl.discard()
    print(f'discarded working copy "{name}" of {parsed.ref} ({clips_changed(dropped)}, dropped)')
    if cleared_preview:
        print("cleared an unanswered dry run: a preview commits nothing, so there was nothing to keep")
    if confirm_outcome == "committed":
        print("confirmed with the Runtime that the unknown request was committed; retained it for exact retry instead of discarding it")
    elif confirm_outcome == "not_committed":
        print("confirmed with the Runtime that the unknown request was not committed; discarded it")
    elif cleared_session:
        print("discarded recoverable connected-session commands")
    if retained_flight:
        print("connected-session request retained for exact retry: its commit outcome is unknown; discard did not undo it")
    elif invalid_outbox:
        print("connected-session outbox could not be verified and was left untouched")
    if kept_count_known:
        print(f"kept {kept_count} pending change(s)")
    print(f"next: timelines checkout {parsed.ref} --project {parsed.project}")
    return 0


@guard(1)
def _cmd_duplicate(parsed: argparse.Namespace) -> int:
    from astrid.sdk.timeline_duplicate import duplicate_timeline

    result = duplicate_timeline(parsed.project, parsed.ref, slug=parsed.slug, name=parsed.name,
                                revision_id=parsed.revision, client=parsed.client)
    print(f"duplicated {parsed.ref} → {result['timeline_id']} ({result['shots']} shots) · head {result['new_head']}")
    for note in result["notes"]:
        print(f"note: {note}")
    print(f"next: timelines show {result['timeline_id']} --project {parsed.project}")
    return 0


@guard(1)
def _cmd_restructure(parsed: argparse.Namespace) -> int:
    """Store each chapter as a shot and the music / wall-crossing clips on the film, after proving the render input is equal."""
    from astrid.sdk.timeline_checkout import Checkout
    from astrid.sdk.timeline_restructure import check_restructure

    tl = Checkout.open(need_project(parsed), parsed.ref, client=parsed.client)
    report, problems, _after = check_restructure(tl)
    for line in report:
        print(line)
    if problems:
        print("restructure REFUSED: the renderer would receive something different:")
        for line in problems:
            print(f"  {line}")
        return 1
    print("equivalence: the renderer input before and after is identical (clips, order, tracks, duration)")
    if parsed.dry_run:
        print(f"dry run: nothing published · next: timelines restructure {parsed.ref} --project {parsed.project}")
        return 0
    if parsed.keep_original:
        from astrid.sdk.timeline_duplicate import duplicate_timeline

        kept = duplicate_timeline(parsed.project, parsed.ref, name=parsed.keep_original, client=parsed.client)
        print(f"kept original head as {kept['timeline_id']} ({parsed.keep_original})")
    receipt = tl.publish(parsed.message or "restructure: chapters as shots, music and wall-crossing clips on the film",
                         client=parsed.client, restructure=True)
    print(f"restructured {parsed.ref} · head {receipt.get('new_head')}"
          + (f" · narration pinned for {len(receipt.get('narration_pinned') or [])} shot(s)" if receipt.get("narration_pinned") else ""))
    if receipt.get("narration_error"):
        print(f"note: {receipt['narration_error']}")
    if parsed.name:
        renamed = parsed.client.timelines.rename(parsed.project, parsed.ref, parsed.name)
        if not renamed.ok:
            return print_result(renamed, as_json=False)
        print(f"named {parsed.ref} → {renamed.data['name']}")
    return 0


def _configure_restructure(subparser: argparse.ArgumentParser) -> None:
    subparser.description = (
        "Store each chapter (from the chapter labels) as a real shot, and the music and any clip crossing a chapter "
        "wall as film-level clips. Editing is unchanged (one flat timeline in film seconds). The change is published only "
        "if the renderer input before and after is identical; --dry-run prints the walls and what goes where."
    )
    from astrid.core.cli.domain_timelines import _add_project_arg

    subparser.add_argument("ref", help="Timeline (UUID, ULID or slug).")
    _add_project_arg(subparser)
    subparser.add_argument("--dry-run", action="store_true", help="Print the plan and the equivalence check; publish nothing.")
    subparser.add_argument("--name", default=None, help="Display name for the restructured timeline.")
    subparser.add_argument("--keep-original", metavar="NAME", default=None,
                           help="Duplicate the current head under this name before restructuring.")
    subparser.add_argument("-m", "--message", default=None, help="Revision message.")
    subparser.set_defaults(handler=_cmd_restructure)


def _configure_discard(subparser: argparse.ArgumentParser) -> None:
    subparser.description = (
        "Drop the working copy and recoverable unsent session intent. A request with an unknown commit outcome "
        "is first confirmed with the Runtime under its original key: a committed request is retained for "
        "exact retry, one that provably cannot land any more is discarded, and one that still cannot be "
        "confirmed is retained. "
        "An unanswered dry run is cleared, since a preview commits nothing."
    )
    _timeline_args(subparser, project_required=False)
    subparser.set_defaults(handler=_cmd_discard)


def _configure_duplicate(subparser: argparse.ArgumentParser) -> None:
    subparser.description = (
        "Create a new timeline holding a copy of this timeline's published head, with new shot ids "
        "(shot ids are global per project). Narration is bound again from the lines' script text when they declare it."
    )
    from astrid.core.cli.domain_timelines import _add_project_arg

    subparser.add_argument("ref", help="Source timeline (UUID, ULID or slug); read only.")
    _add_project_arg(subparser)
    subparser.add_argument("--slug", default=None, help="Slug for the new timeline (default: its generated id).")
    subparser.add_argument("--name", default=None, help="Display name for the duplicate.")
    subparser.add_argument("--revision", default=None, help="Copy this parent revision instead of the current head.")
    subparser.set_defaults(handler=_cmd_duplicate)


def _cmd_rename(parsed: argparse.Namespace) -> int:
    result = parsed.client.timelines.rename(need_project(parsed), parsed.ref, parsed.name)
    return print_result(result, as_json=parsed.json)


def _configure_rename(subparser: argparse.ArgumentParser) -> None:
    from astrid.core.cli.domain_timelines import _add_json_flag, _add_project_arg

    subparser.add_argument("ref", help="Timeline id or slug.")
    subparser.add_argument("name", help="New display name.")
    _add_project_arg(subparser)
    _add_json_flag(subparser)
    subparser.set_defaults(handler=_cmd_rename)

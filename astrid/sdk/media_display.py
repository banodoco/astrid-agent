"""Display helpers for media ids: what a person sees where a media item is shown.

The contract is :mod:`astrid.sdk.media_ids`. These helpers only gather the digests that a
display needs and format them; they never store anything and never change a stored key.

* :func:`project_digests` reads the project's media digests once, so a command can grow a
  short id past 8 characters when another digest shares the prefix.
* :func:`result_outputs` / :func:`output_media_rows` pick a task's real outputs (not logs)
  out of ``result.outputs``.
* :func:`short_key` shortens an asset key that embeds a whole digest, for display only.
* :func:`bundle_media_shorts` gives the short id of every media digest in a timeline bundle's
  asset registries (the timeline commands have no client, so the timeline's own media is the
  universe it grows within).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from .media_ids import MIN_PREFIX, canonical_digest, short_media_ids

__all__ = [
    "asset_label",
    "clip_asset_text",
    "bundle_media_shorts",
    "entry_digest",
    "entry_short",
    "internal_asset_entry",
    "output_media_rows",
    "output_short_ids",
    "outputs_section",
    "project_digests",
    "result_outputs",
    "short_key",
]

#: A whole digest inside text (optionally labelled ``sha256:`` / ``sha256-``): 64 hex, not part of a longer run.
_EMBEDDED = re.compile(r"(?:sha256[:-])?(?<![0-9A-Fa-f])([0-9A-Fa-f]{64})(?![0-9A-Fa-f])")


def short_key(key: Any) -> str:
    """*key* for display: every embedded 64-hex digest becomes its first 8 characters.

    ``initial-40da36c6…`` (72 characters) becomes ``initial-40da36c6``. Display only: the stored
    key is never renamed, and text with no whole digest in it is returned unchanged."""
    text = str(key if key is not None else "")
    return _EMBEDDED.sub(lambda match: match.group(1)[:MIN_PREFIX].lower(), text)


def entry_digest(entry: Any) -> str | None:
    """The canonical digest of a registry entry (``media_id``, else ``content_sha256``), if it has one."""
    if not isinstance(entry, Mapping):
        return None
    return canonical_digest(entry.get("media_id")) or canonical_digest(entry.get("content_sha256"))


def project_digests(client: Any, project: Any) -> list[str] | None:
    """Every media digest in *project* (run files included), or ``None`` when the listing is unreadable.

    One paged read of ``client.media.list``, the same read ``media show`` makes. A caller that gets
    ``None`` prints 8 characters and relies on the resolver refusing an ambiguous id."""
    from .pagination import paged_rows

    lister = getattr(getattr(client, "media", None), "list", None)
    if not callable(lister) or not project:
        return None
    rows = paged_rows(lister, project)
    if rows is None:
        return None
    digests = []
    for row in rows:
        if isinstance(row, Mapping):
            digest = canonical_digest(row.get("digest")) or canonical_digest(row.get("object_id"))
            if digest is not None:
                digests.append(digest)
    return digests


def result_outputs(task: Any) -> list[Mapping[str, Any]]:
    """The rows of a task's ``result.outputs`` (every role)."""
    result = task.get("result") if isinstance(task, Mapping) else None
    outputs = result.get("outputs") if isinstance(result, Mapping) else None
    return [row for row in outputs if isinstance(row, Mapping)] if isinstance(outputs, list) else []


def output_media_rows(task_or_rows: Any) -> tuple[list[Mapping[str, Any]], int]:
    """``(non-log outputs, number of logs)`` of a task, or of a list of output rows."""
    rows = task_or_rows if isinstance(task_or_rows, list) else result_outputs(task_or_rows)
    rows = [row for row in rows if isinstance(row, Mapping)]
    logs = [row for row in rows if row.get("role") == "log"]
    return [row for row in rows if row.get("role") != "log"], len(logs)


def _row_digest(row: Mapping[str, Any]) -> str | None:
    return canonical_digest(row.get("digest")) or canonical_digest(row.get("object_id"))


def output_short_ids(rows: Iterable[Mapping[str, Any]], universe: Iterable[Any] | None = None) -> dict[str, str]:
    """``{canonical digest: short id}`` for the digests of output *rows*, grown within *universe* when given."""
    return short_media_ids((d for d in map(_row_digest, rows) if d), universe=universe)


def _asset_maps(node: Any) -> Iterable[Mapping[str, Any]]:
    if isinstance(node, Mapping):
        assets = node.get("assets")
        if isinstance(assets, Mapping) and assets and all(isinstance(v, Mapping) for v in assets.values()):
            yield assets
        for value in node.values():
            if isinstance(value, (Mapping, list)):
                yield from _asset_maps(value)
    elif isinstance(node, list):
        for value in node:
            yield from _asset_maps(value)


def bundle_media_shorts(bundle: Any) -> dict[str, str]:
    """``{canonical digest: short id}`` for every media digest in a timeline bundle's asset registries.

    Unique within the timeline's own media, at least 8 characters. Offline: the timeline views have
    no project listing, so a longer prefix shared with media outside the timeline is not seen here;
    a typed short id is checked against the whole project by the resolver."""
    digests = {d for assets in _asset_maps(bundle) for entry in assets.values() if (d := entry_digest(entry))}
    return short_media_ids(digests)


def outputs_section(rows: Iterable[Mapping[str, Any]], universe: Iterable[Any] | None = None, *,
                    logs_hint: str = "") -> list[str]:
    """Human lines for a finished task's outputs: role, file name, short id, media type; then a log count.

    *rows* are ``result.outputs`` rows; logs are counted, not listed (``logs_hint`` says where to read
    them). Empty when there is nothing to show. The full digest is never printed here."""
    shown, logs = output_media_rows(list(rows))
    if not shown and not logs:
        return []
    shorts = output_short_ids(shown, universe)
    lines = [f"outputs: {len(shown)}"]
    for row in shown:
        digest = _row_digest(row)
        lines.append("  " + "  ".join(part for part in (
            str(row.get("role") or "-"), str(row.get("filename") or row.get("name") or "-"),
            shorts.get(digest, "-") if digest else "-", str(row.get("media_type") or "-")) if part))
    if logs:
        lines.append(f"  + {logs} log{'s' if logs != 1 else ''}" + (f" ({logs_hint})" if logs_hint else ""))
    return lines


def entry_short(entry: Any, shorts: Mapping[str, str]) -> str | None:
    """The short id of a registry entry's media (``None`` when it has no digest)."""
    digest = entry_digest(entry)
    return shorts.get(digest) if digest else None


def clip_asset_text(key: Any, short: str | None, sep: str = "  ") -> str:
    """What a clip line shows for its asset: ``media <short id>``, after the key when the key is a name.

    A key that embeds a whole digest (``initial-<64 hex>``) is left out when the media id is known:
    the Runtime makes those digests from the variant, not the content, so shortened beside the media
    id they read as a second media id that resolves to nothing. The key stays in the asset views,
    where it is the address."""
    text = str(key if key is not None else "")
    if not short:
        return short_key(text)
    if _EMBEDDED.search(text):
        return f"media {short}"
    return f"{text}{sep}media {short}"


def asset_label(key: Any, entry: Any, shorts: Mapping[str, str]) -> str:
    """An asset key for a clip line: see :func:`clip_asset_text`."""
    return clip_asset_text(key, entry_short(entry, shorts))


def internal_asset_entry(internal: Any, key: Any) -> Mapping[str, Any] | None:
    """The registry entry of asset *key* in a shot's (or the parent's) internal timeline, if any."""
    if not isinstance(internal, Mapping) or not isinstance(key, str):
        return None
    for holder in (internal, internal.get("config")):
        registry = holder.get("registry") if isinstance(holder, Mapping) else None
        assets = registry.get("assets") if isinstance(registry, Mapping) else None
        entry = assets.get(key) if isinstance(assets, Mapping) else None
        if isinstance(entry, Mapping):
            return entry
    return None

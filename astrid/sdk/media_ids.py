"""The one media-id contract: how a media id is shown, accepted, stored and classified.

A media item is identified by its content digest, ``sha256:<64 lowercase hex>``. That
canonical digest is the identity; people see and type a short id for it.

Display
    The *short id* is the shortest prefix of the digest's hex that is unique among the
    project's media digests, and at least ``MIN_PREFIX`` (8) characters: lowercase, with no
    ``sha256:`` label. When another digest shares the prefix, the display grows until it is
    unique, as git does. Compute it with :func:`short_media_ids` (a set) or
    :func:`short_media_id` (one digest). The full 64-hex digest is shown to people nowhere;
    it appears only in ``--json`` output and in receipts.

Input
    :func:`resolve_media_ref` is the one resolver. Scoped to one project, it accepts:

    * a short id, or any unique prefix of 8 or more hex characters (with or without the
      ``sha256:`` label);
    * the full ``sha256:<64 hex>`` or the bare 64-hex digest (any letter case);
    * ``run:<run>[/<port>][#n]`` and ``task:<task>[/<port>][#n]``, the n-th output of a run
      or task;
    * ``ref:<name or id>[#n]``, a reference's primary image or its n-th media.

    Refusals are distinct (:class:`MediaIdError.kind`): an *ambiguous* prefix lists its
    matches by short id and filename; a *miss* says no media in the project matches; a
    *malformed* id says the text is not any media id form; a prefix under 8 characters is
    *too_short*.

Storage
    Never persist a prefix, a short id or a handle (``run:``, ``task:``, ``ref:``). Every
    write stores the canonical full digest. :func:`resolve_media_ref` returns only that, and
    :func:`require_canonical_digest` is the guard it applies to its own return value; call it
    (or resolve first) before any write that records a media id.

Classification
    Media rows are real media (image, video, audio) or run files (logs, JSON receipts,
    zips, code). :func:`is_placeable_media` decides by the row's ``media_type`` for now. A
    Runtime-side classification will replace it in a follow-up project; callers should use
    the helper, never test ``media_type`` themselves.

Every command that takes a media id resolves it here. Nothing else matches digests by hand.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

__all__ = [
    "CANONICAL_PREFIX",
    "MIN_PREFIX",
    "MediaIdError",
    "canonical_digest",
    "media_id_text",
    "resolve_media_id",
    "resolve_project_media",
]

CANONICAL_PREFIX = "sha256:"
MIN_PREFIX = 8
_FULL = re.compile(r"[0-9a-f]{64}")
_HEX = re.compile(r"[0-9a-f]+")
_LISTED_MATCHES = 10


class MediaIdError(ValueError):
    """A media id that names no media, or more than one. ``code`` is a DomainResult error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def canonical_digest(value: Any) -> str | None:
    """``sha256:<64 lowercase hex>`` for a full digest in any accepted spelling, else ``None``."""
    if not isinstance(value, str):
        return None
    digest = value.strip().lower().removeprefix(CANONICAL_PREFIX)
    return CANONICAL_PREFIX + digest if _FULL.fullmatch(digest) else None


def media_id_text(value: Any) -> str:
    """The printed form of a media id: canonical when it is a digest, otherwise the value unchanged."""
    canonical = canonical_digest(value)
    return canonical if canonical is not None else str(value)


def _no_match(project: Any, text: str) -> MediaIdError:
    return MediaIdError("not_found", f"no media in project {project} matches {text}")


def _row_digest(row: Mapping[str, Any]) -> str | None:
    return canonical_digest(row.get("digest")) or canonical_digest(row.get("object_id"))


def resolve_project_media(rows: Iterable[Any], project: Any, ref: Any) -> Mapping[str, Any]:
    """The project media row that *ref* names. Raises :class:`MediaIdError`.

    *rows* is the project's media listing (``digest`` and ``object_id`` per row).
    A runtime id stored verbatim as ``object_id`` (not a digest) still matches exactly.
    """
    text = str(ref if ref is not None else "").strip()
    listed = [row for row in rows if isinstance(row, Mapping)]
    if not text:
        raise MediaIdError("validation_error", "media id is empty")
    for row in listed:
        if text in (str(row.get("digest") or ""), str(row.get("object_id") or "")):
            return row
    full = canonical_digest(text)
    if full is not None:
        for row in listed:
            if full in (canonical_digest(row.get("digest")), canonical_digest(row.get("object_id"))):
                return row
        raise _no_match(project, text)
    hexpart = text.lower().removeprefix(CANONICAL_PREFIX)
    if not _HEX.fullmatch(hexpart):
        raise _no_match(project, text)
    if len(hexpart) < MIN_PREFIX:
        raise MediaIdError(
            "validation_error",
            f"media id {text} is too short: give the full sha256 or at least {MIN_PREFIX} hex characters of it",
        )
    matches: dict[str, Mapping[str, Any]] = {}
    for row in listed:
        digest = _row_digest(row)
        if digest is not None and digest[len(CANONICAL_PREFIX):].startswith(hexpart):
            matches.setdefault(digest, row)
    if not matches:
        raise _no_match(project, text)
    if len(matches) > 1:
        lines = [
            f"{digest}  {row.get('filename') or ''}".rstrip()
            for digest, row in sorted(matches.items())[:_LISTED_MATCHES]
        ]
        more = len(matches) - len(lines)
        raise MediaIdError(
            "validation_error",
            f"media id {text} is ambiguous in project {project}: it matches {len(matches)} media. "
            "Give a longer prefix or the full id:\n  " + "\n  ".join(lines)
            + (f"\n  ... and {more} more" if more > 0 else ""),
        )
    return next(iter(matches.values()))


def resolve_media_id(client: Any, project: str, ref: Any) -> str:
    """The canonical digest of *ref* in *project*. Full digests are normalised with no lookup;
    anything else goes through ``client.media.show``, which resolves it. Raises :class:`MediaIdError`."""
    full = canonical_digest(ref)
    if full is not None:
        return full
    shown = client.media.show(project, str(ref))
    if not getattr(shown, "ok", False):
        error = getattr(shown, "error", None)
        code = str(getattr(error, "code", None) or "not_found")
        raise MediaIdError(code, str(getattr(error, "message", None) or _no_match(project, str(ref)).message))
    digest = _row_digest(shown.data) if isinstance(shown.data, Mapping) else None
    if digest is None:
        raise MediaIdError("protocol_error", f"media {ref} has no sha256 digest in project {project}")
    return digest

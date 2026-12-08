"""The one media-id contract: how a media id is shown, accepted, stored and classified.

A media item is identified by its content digest, ``sha256:<64 lowercase hex>``. That
canonical digest is the identity; people see and type a short id for it.

Display
    The *short id* is the shortest prefix of the digest's hex that is unique among the
    project's media digests (run files included, other projects not), and at least
    ``MIN_PREFIX`` (8) characters: lowercase, no ``sha256:`` label. When another digest shares
    the prefix, the display grows until it is unique, as git does. The minimum is fixed at 8
    even where fewer characters would be unique, so a displayed id is never refused as too
    short. :func:`short_media_ids` computes it for a batch (``universe`` widens the set it must
    be unique within; without one the batch is the universe); :func:`short_media_id` for one
    digest. At 8 hex, a wrong display from an incomplete batch is negligibly unlikely. The
    Runtime will later return ``short_id`` on every media row, and clients will prefer it.
    The full 64-hex digest is hidden from people: it appears only in ``--json`` and in
    receipts and logs, where it is printed followed by the short id.

Input
    :func:`resolve_media_ref` is the one resolver. Scoped to one project, it accepts:

    * a short id, or any unique prefix of 8 or more hex characters (the ``sha256:`` label is
      optional);
    * the full ``sha256:<64 hex>`` or the bare 64-hex digest;
    * ``run:<run>[/<port>][#n]`` and ``task:<task>[/<port>][#n]``, the n-th output of a run or
      task;
    * ``ref:<name or id>[#n]``, a reference's primary image or its n-th media.

    A bare 64-hex string is always a digest; a bare 8-63 hex string is a prefix. The text is
    normalised first: whitespace and trailing punctuation are stripped, a trailing ``...`` or
    the ellipsis copied from a truncated display is dropped, hex is lowercased. ``run:``,
    ``task:`` and ``ref:`` resolve inside the given project, and the media they name must
    belong to it. It returns a :class:`MediaRef` (``digest``, ``short_id``, ``filename``,
    ``media_type``, ``size``, ``source_handle``); :func:`resolve_media_digest` is the
    convenience that returns just the digest, and needs no lookup for a full digest.
    ``resolve_media_id`` is a deprecated alias of it.

    Refusals are :class:`MediaIdError`, told apart by ``kind``: ``empty``; ``malformed``
    (not any media id form, including non-hex text); ``too_short`` (hex under 8 characters);
    ``miss`` (nothing in the project matches); ``ambiguous`` (several match; the message and
    ``matches`` list up to 10 as short id, digest, filename and media type, and ``total``
    counts them all). ``code`` keeps its DomainResult value for compatibility.

    Command-line options that take a path or a media id try the file first. A bare 8-63 hex
    argument that is also a file in the working directory is refused: write ``./name`` or the
    ``sha256:`` form.

Storage
    Never persist a prefix, a short id or a handle (``run:``, ``task:``, ``ref:``). Every
    write stores the canonical full digest. The guard is at the write boundary, not the
    resolver: :func:`require_canonical_digest` is applied where a media id enters a stored
    payload (shot plans, reference create and associate, shots add), and those paths resolve
    their input first.

Classification
    Rows are real media (image, video, audio) or run files (logs, JSON receipts, zips, code).
    :func:`listed_by_default` decides what a media listing shows without ``--all``: by
    ``media_type`` for now, excluding thumbnails and derived artefacts where the row's
    ``role`` or ``relation`` says so; masks stay listed. It only controls default listing:
    ``--all`` shows everything and every id resolves regardless, so never use it to reject
    input. A Runtime-side classification will replace it in a follow-up project.

Later (follow-up plan, not in this module): a Runtime resolve route and a wire mapping of
``kind`` to status: malformed and too_short 400, miss 404, ambiguous 409 with the matches,
the same ``kind`` string on the wire.

Skills teach ids as ``<media-id>``, with one real-looking example such as ``74b9c3d7``; ids
are project-specific, so run ``media list`` to see yours.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "CANONICAL_PREFIX",
    "DIGEST_RE",
    "HEX_ID_RE",
    "MIN_PREFIX",
    "OUTPUT_HANDLE_RE",
    "MediaIdError",
    "MediaRef",
    "canonical_digest",
    "is_media_id_text",
    "listed_by_default",
    "media_id_text",
    "normalize_media_ref",
    "require_canonical_digest",
    "resolve_media_digest",
    "resolve_media_id",
    "resolve_media_ref",
    "resolve_project_media",
    "short_media_id",
    "short_media_ids",
]

CANONICAL_PREFIX = "sha256:"
MIN_PREFIX = 8
#: The one canonical digest regex: ``sha256:<64 lowercase hex>``.
DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
#: A bare or labelled hex id of 8-64 characters (a prefix or a full digest), any letter case.
HEX_ID_RE = re.compile(r"(?:sha256:)?[0-9a-fA-F]{8,64}")
#: ``run:<id>[/<port>][#n]`` / ``task:...``: the n-th output of a run or task.
OUTPUT_HANDLE_RE = re.compile(r"(run|task):([0-9A-Za-z_-]+)(?:/([A-Za-z0-9_.-]+))?(?:#(\d+))?")
_FULL = re.compile(r"[0-9a-f]{64}")
_HEX = re.compile(r"[0-9a-f]+")
_LISTED_MATCHES = 10
_MEDIA_TYPES = ("image/", "video/", "audio/")
_ARTEFACT_ROLES = frozenset({"thumbnail", "derived"})
_HANDLE_PREFIXES = ("run:", "task:", "ref:")


class MediaIdError(ValueError):
    """A media id that cannot be resolved. ``code`` is a DomainResult error code.

    ``kind`` is ``empty``, ``malformed``, ``too_short``, ``miss`` or ``ambiguous``; any other
    failure (an unreadable Runtime) keeps its own ``code`` and has kind ``other``. An
    ambiguous refusal carries ``matches`` (at most 10 of ``{short_id, digest, filename,
    media_type}``) and ``total``."""

    def __init__(self, code: str, message: str, kind: str = "other", *,
                 matches: list[dict[str, Any]] | None = None, total: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.kind = kind
        self.matches = list(matches or [])
        self.total = total if total is not None else len(self.matches)


@dataclass(frozen=True)
class MediaRef:
    """A resolved media item. ``digest`` is the canonical full digest, the only thing to store."""

    digest: str
    short_id: str
    filename: str = ""
    media_type: str = ""
    size: int = 0
    source_handle: str | None = None


def canonical_digest(value: Any) -> str | None:
    """``sha256:<64 lowercase hex>`` for a full digest in any accepted spelling, else ``None``."""
    if not isinstance(value, str):
        return None
    digest = value.strip().lower().removeprefix(CANONICAL_PREFIX)
    return CANONICAL_PREFIX + digest if _FULL.fullmatch(digest) else None


def require_canonical_digest(value: Any) -> str:
    """*value* as the canonical full digest, or :class:`MediaIdError`. The guard at every write
    boundary: a prefix, short id or handle is never stored."""
    canonical = canonical_digest(value)
    if canonical is None:
        raise MediaIdError("validation_error",
                           f"refusing to store {value!r}: only a canonical sha256:<64 hex> digest is persisted",
                           "malformed")
    return canonical


def registry_content_sha256(value: Any) -> Any:
    """The asset registry spelling of ``content_sha256``: the bare 64-hex digest.

    Runtime media ids are ``sha256:<hex>``; the readers' registry schema stores the
    digest without its prefix. A value that is not a full digest is returned unchanged
    so the readers' own check reports it.
    """
    canonical = canonical_digest(value)
    return canonical.removeprefix(CANONICAL_PREFIX) if canonical is not None else value


def media_id_text(value: Any) -> str:
    """The printed form of a media id: canonical when it is a digest, otherwise the value unchanged."""
    canonical = canonical_digest(value)
    return canonical if canonical is not None else str(value)


def listed_by_default(row: Any) -> bool:
    """True when a media listing shows *row* without ``--all``: image, video or audio, not a
    thumbnail or derived artefact (by the row's ``role``/``relation``). Masks stay listed.

    Only a listing default: never use it to reject an id. A Runtime classification comes later."""
    if not isinstance(row, Mapping):
        return False
    media_type = row.get("media_type")
    if not (isinstance(media_type, str) and media_type.strip().lower().startswith(_MEDIA_TYPES)):
        return False
    return not any(str(row.get(key) or "").lower() in _ARTEFACT_ROLES for key in ("role", "relation"))


def short_media_ids(digests: Iterable[Any], universe: Iterable[Any] | None = None) -> dict[str, str]:
    """``{canonical digest: short id}`` for *digests*: the shortest hex prefix unique within
    *universe* (default: *digests* themselves) and at least ``MIN_PREFIX``, no label.
    Non-digests are ignored; duplicates and spellings collapse."""
    batch = {d for d in map(canonical_digest, digests) if d is not None}
    everything = sorted(batch | {d for d in map(canonical_digest, universe or ()) if d is not None})
    hexes = [d[len(CANONICAL_PREFIX):] for d in everything]
    shorts: dict[str, str] = {}
    for index, digest in enumerate(everything):
        if digest not in batch:
            continue
        need = MIN_PREFIX
        for other in (hexes[index - 1] if index else None, hexes[index + 1] if index + 1 < len(hexes) else None):
            if other is not None:
                shared = 0
                while shared < 64 and hexes[index][shared] == other[shared]:
                    shared += 1
                need = max(need, shared + 1)
        shorts[digest] = hexes[index][:need]
    return shorts


def short_media_id(digest: Any, project_digests: Iterable[Any]) -> str | None:
    """The short id of *digest* among *project_digests* (it counts even if absent from them);
    ``None`` when *digest* is not a digest."""
    canonical = canonical_digest(digest)
    if canonical is None:
        return None
    return short_media_ids([canonical], universe=project_digests)[canonical]


def normalize_media_ref(value: Any) -> str:
    """Clean text typed or copied from a display: strip whitespace, a trailing ellipsis and
    trailing punctuation, and lowercase hex ids. Handles (``run:``/``task:``/``ref:``) keep
    their case and only lose surrounding whitespace."""
    text = str(value if value is not None else "").strip()
    if text.lower().startswith(_HANDLE_PREFIXES):
        return text
    text = text.rstrip("….").rstrip(" \t.,;:)]}>'\"`")
    text = text.rstrip("….").strip()
    lowered = text.lstrip("([{<'\"`").strip().lower()
    return lowered if HEX_ID_RE.fullmatch(lowered) else text


def is_media_id_text(value: Any) -> bool:
    """True when *value* has the shape of a media id: a digest, a hex prefix of 8+ characters
    (optionally labelled) or a ``run:``/``task:``/``ref:`` handle. Shape only; nothing is looked up."""
    if not isinstance(value, str):
        return False
    text = normalize_media_ref(value)
    if text.startswith("ref:"):
        return len(text) > 4
    return bool(OUTPUT_HANDLE_RE.fullmatch(text) or HEX_ID_RE.fullmatch(text))


def _row_digest(row: Mapping[str, Any]) -> str | None:
    return canonical_digest(row.get("digest")) or canonical_digest(row.get("object_id"))


def _miss(project: Any, text: str) -> MediaIdError:
    return MediaIdError("not_found", f"no media in project {project} matches {text}", "miss")


def _malformed(text: str) -> MediaIdError:
    # ``not_found`` is the code non-hex text always had; ``kind`` is what tells it from a miss.
    return MediaIdError(
        "not_found",
        f"{text!r} is not a media id: give a short id (8+ hex), a sha256 digest, "
        "run:<run>[/<port>][#n], or ref:<name>[#n]",
        "malformed",
    )


def resolve_project_media(rows: Iterable[Any], project: Any, ref: Any) -> Mapping[str, Any]:
    """The project media row that a digest, prefix or short id names. Raises :class:`MediaIdError`.

    *rows* is the project's media listing (``digest`` and ``object_id`` per row).
    A runtime id stored verbatim as ``object_id`` (not a digest) still matches exactly.
    """
    raw = str(ref if ref is not None else "").strip()
    text = normalize_media_ref(raw)
    listed = [row for row in rows if isinstance(row, Mapping)]
    if not text:
        raise MediaIdError("validation_error", "media id is empty", "empty")
    for row in listed:
        if raw in (str(row.get("digest") or ""), str(row.get("object_id") or "")):
            return row
    full = canonical_digest(text)
    if full is not None:
        for row in listed:
            if full in (canonical_digest(row.get("digest")), canonical_digest(row.get("object_id"))):
                return row
        raise _miss(project, text)
    hexpart = text.removeprefix(CANONICAL_PREFIX)
    if not _HEX.fullmatch(hexpart):
        raise _malformed(raw)
    if len(hexpart) < MIN_PREFIX:
        raise MediaIdError(
            "validation_error",
            f"media id {text} is too short: give the full sha256 or at least {MIN_PREFIX} hex characters of it",
            "too_short",
        )
    matches: dict[str, Mapping[str, Any]] = {}
    for row in listed:
        digest = _row_digest(row)
        if digest is not None and digest[len(CANONICAL_PREFIX):].startswith(hexpart):
            matches.setdefault(digest, row)
    if not matches:
        raise _miss(project, text)
    if len(matches) > 1:
        shorts = short_media_ids(matches, universe=(_row_digest(row) for row in listed))
        shown = sorted(matches.items())[:_LISTED_MATCHES]
        records = [
            {"short_id": shorts[digest], "digest": digest, "filename": str(row.get("filename") or ""),
             "media_type": str(row.get("media_type") or "")}
            for digest, row in shown
        ]
        lines = [f"{item['short_id']}  {item['filename']}".rstrip() for item in records]
        more = len(matches) - len(lines)
        raise MediaIdError(
            "validation_error",
            f"media id {text} is ambiguous in project {project}: it matches {len(matches)} media. "
            "Give a longer prefix:\n  " + "\n  ".join(lines)
            + (f"\n  ... and {more} more" if more > 0 else ""),
            "ambiguous", matches=records, total=len(matches),
        )
    return next(iter(matches.values()))


def resolve_media_ref(client: Any, project: str, ref: Any) -> MediaRef:
    """The media that *ref* names in *project*: the one resolver. Raises :class:`MediaIdError`.

    *ref* is a short id or unique prefix (8+ hex), a full or bare digest, ``run:``/``task:``
    ``<id>[/<port>][#n]``, or ``ref:<name or id>[#n]``; see the module docstring. The digest
    in the result is always canonical (:func:`require_canonical_digest` is applied to it)."""
    text = normalize_media_ref(ref)
    if not text:
        raise MediaIdError("validation_error", "media id is empty", "empty")
    if text.startswith("ref:") or OUTPUT_HANDLE_RE.fullmatch(text):
        return _resolve_handle(client, project, text)
    if text.lower().startswith(_HANDLE_PREFIXES):
        raise _malformed(text)
    return _resolve_by_show(client, project, text, str(ref).strip())


def resolve_media_digest(client: Any, project: str, ref: Any) -> str:
    """The canonical full digest of *ref* in *project*. A full digest is normalised with no lookup."""
    full = canonical_digest(normalize_media_ref(ref))
    if full is not None:
        return full
    return resolve_media_ref(client, project, ref).digest


def resolve_media_id(client: Any, project: str, ref: Any) -> str:
    """Deprecated alias of :func:`resolve_media_digest`."""
    return resolve_media_digest(client, project, ref)


def _record(row: Mapping[str, Any], source: str | None) -> MediaRef:
    digest = require_canonical_digest(_row_digest(row))
    return MediaRef(
        digest=digest,
        short_id=str(row.get("short_id") or digest[len(CANONICAL_PREFIX):][:MIN_PREFIX]),
        filename=str(row.get("filename") or ""),
        media_type=str(row.get("media_type") or ""),
        size=int(row.get("size") or row.get("size_bytes") or 0),
        source_handle=source,
    )


def _resolve_by_show(client: Any, project: str, text: str, raw: str) -> MediaRef:
    shown = client.media.show(project, text)
    if not getattr(shown, "ok", False):
        error = getattr(shown, "error", None)
        code = str(getattr(error, "code", None) or "not_found")
        message = str(getattr(error, "message", None) or _miss(project, text).message)
        details = getattr(error, "details", None)
        details = details if isinstance(details, Mapping) else {}
        kind = str(details.get("kind") or "")
        if kind not in {"empty", "malformed", "too_short", "miss", "ambiguous"}:
            kind = "miss" if code == "not_found" else "other"
            if code == "validation_error":
                kind = "ambiguous" if "ambiguous" in message else "too_short" if "too short" in message else "other"
        if kind == "miss" and _HEX.fullmatch(text.removeprefix(CANONICAL_PREFIX)) is None:
            raise _malformed(raw)
        raise MediaIdError(code, message, kind, matches=list(details.get("matches") or []),
                           total=details.get("total"))
    if not isinstance(shown.data, Mapping) or _row_digest(shown.data) is None:
        raise MediaIdError("protocol_error", f"media {text} has no sha256 digest in project {project}")
    return _record(shown.data, None)


def _resolve_handle(client: Any, project: str, text: str) -> MediaRef:
    from .media_handles import MediaHandleError, resolve_media_handle  # media_handles imports this module

    try:
        descriptor, _ = resolve_media_handle(client, project, text)
    except MediaHandleError as exc:
        raise MediaIdError("not_found", str(exc), "miss") from exc
    return _record(descriptor, text)

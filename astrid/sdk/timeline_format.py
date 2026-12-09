"""Shared constants and reference scanning for ``.astrid`` timeline archives.

Format history:

* ``astrid.timeline/1`` - manifest, timeline and exactly the media the
  compiler's dependency closure lists (clips and text bindings).
* ``astrid.timeline/2`` - the same, plus (a) every other project media object the
  timeline document references (shot plan inputs, takes, steps, ...) so those
  references resolve after import, and (b) optional ``documents/<id>.json``
  entries listed in the manifest ``documents`` array.

Importers accept both; an archive of any other format is "made with a newer
Astrid".
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

FORMAT_V1 = "astrid.timeline/1"
FORMAT_V2 = "astrid.timeline/2"
FORMAT = FORMAT_V2
SUPPORTED_FORMATS = (FORMAT_V1, FORMAT_V2)

SAFE_NAME_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-"
DOCUMENT_ENTRY = re.compile(r"^documents/[A-Za-z0-9_.%~-]+\.json$")

_OBJECT_REF = re.compile(r"^sha256:([0-9a-f]{64})$")
_BARE_DIGEST = re.compile(r"^[0-9a-f]{64}$")
# Bare 64-hex strings are only media identities under these keys; everywhere else
# (revision ids, variant ids) they are unrelated hashes.
_BARE_MEDIA_KEYS = frozenset({"media", "media_id", "mediaId"})

# Project documents that are owned by Runtime or travel by another route.
EXCLUDED_DOCUMENT_KINDS = frozenset({
    "media.transcript",       # carried (and re-keyed) as transcripts/
    "timeline.composition",   # immutable timeline recovery material
    "astrid.preferences",     # owner-bound preference document
    "astrid.project-pack",    # project packs cannot travel yet
})
EXCLUDED_DOCUMENT_ID_PREFIXES = ("timeline:", "preferences:")


def is_exportable_document(document_id: str, kind: str) -> bool:
    return (bool(document_id) and bool(kind) and kind not in EXCLUDED_DOCUMENT_KINDS
            and not document_id.startswith(EXCLUDED_DOCUMENT_ID_PREFIXES))


def referenced_media(document: Any) -> dict[str, bool]:
    """Every candidate media sha256 a timeline document refers to.

    Returns ``{hex digest: referenced_from_a_shot_plan}``. A candidate is a
    ``sha256:<hex>`` string (or bare hex under a ``media`` key). Values held
    under ``*digest`` / ``*hash`` keys are content identities of documents or
    revisions, not media, and are skipped. Candidates are only candidates: the
    exporter keeps those that resolve to project media objects.
    """
    found: dict[str, bool] = {}

    def add(digest: str, in_plan: bool) -> None:
        found[digest] = found.get(digest, False) or in_plan

    def walk(value: Any, key: str, in_plan: bool) -> None:
        if isinstance(value, Mapping):
            for raw_key, child in value.items():
                child_key = str(raw_key)
                walk(child, child_key, in_plan or child_key == "plan")
        elif isinstance(value, (list, tuple)):
            for child in value:
                walk(child, key, in_plan)
        elif isinstance(value, str):
            lowered = key.lower()
            if lowered.endswith(("digest", "hash")):
                return
            match = _OBJECT_REF.match(value)
            if match:
                add(match.group(1), in_plan)
            elif key in _BARE_MEDIA_KEYS and _BARE_DIGEST.match(value):
                add(value, in_plan)

    walk(document, "", False)
    return found

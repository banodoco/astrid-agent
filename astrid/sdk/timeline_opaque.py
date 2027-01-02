"""Which authored fields are opaque extension data.

``extension_fields`` (the authoring bundle's opaque fields) and each URI-named
namespace (``urn:vendor:feature``) of an ``extensions`` object belong to their
author. Export, element inventory and id remapping carry them verbatim: never
stripped, normalized, followed, inventoried, or searched for ids.
"""
from __future__ import annotations

import re

__all__ = ["is_opaque"]

_NAMESPACE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def is_opaque(parent_key: str, key: str) -> bool:
    """True when ``key`` under ``parent_key`` starts authored extension data."""
    return key == "extension_fields" or (parent_key == "extensions" and bool(_NAMESPACE.match(key)))

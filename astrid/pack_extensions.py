"""Upper facade: the extension surface ``astrid.core.pack`` calls.

``astrid.core.pack`` must not import ``astrid.core.extensions`` — the
cross-package import-cycle gate stated at ``astrid/core/pack/relationships.py``.
This module sits above both packages, beside :mod:`astrid.pack_validation`, and
re-exports the one-way extension surface pack needs. The direction stays
``astrid.core.pack -> astrid.pack_extensions -> astrid.core.extensions`` and
never the reverse, so no ``extensions <-> pack`` pair enters the gate.
"""

from __future__ import annotations

from astrid.core.extensions.model import (  # noqa: F401
    Contribution,
    ExtensionPoint,
    ManifestError,
    parse_contribution,
    parse_point,
)
from astrid.core.extensions.point_help import (  # noqa: F401
    GUIDE_ANCHOR,
    GUIDE_PATH,
    describe_point,
    extension_problem_lines,
    render_point_help,
    resolve_point,
    scaffold_contribution,
    validate_root_extensions,
)
from astrid.core.extensions.refs import one_line, parse_ref  # noqa: F401
from astrid.core.extensions.registry import ExtensionRegistry, _import_ref  # noqa: F401
from astrid.core.extensions.sidecar import iter_extension_manifests  # noqa: F401

__all__ = [
    "Contribution",
    "ExtensionPoint",
    "ExtensionRegistry",
    "GUIDE_ANCHOR",
    "GUIDE_PATH",
    "ManifestError",
    "describe_point",
    "extension_problem_lines",
    "iter_extension_manifests",
    "one_line",
    "parse_contribution",
    "parse_point",
    "parse_ref",
    "render_point_help",
    "resolve_point",
    "scaffold_contribution",
    "validate_root_extensions",
]

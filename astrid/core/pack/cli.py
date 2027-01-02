""":mod:`astrid.core.pack.cli` — Canonical pack CLI implementation.

This is the canonical home for the ``astrid packs`` CLI machinery.

``build_parser`` lives in ``.cli_parser``, the validate/new/list/status handlers
in ``.cli_basic``, inspect helpers in ``.cli_inspect``, and agent-index/search
handlers in ``.cli_search``.  This module re-exports the canonical definitions from
each split module.
"""

from __future__ import annotations

import argparse
import sys
from typing import Optional

from astrid.core.contracts.errors import AstridError

# ── Re-exports from validate — tests access via cli namespace ──
from astrid.core.pack.validate import (  # noqa: E402, F401
    extract_trust_summary,
    validate_pack,
)

from ._cli_shared import (  # noqa: E402
    _TAXONOMY_FIELDS,
    _pack_payload,
    _pack_taxonomy,
    _print_taxonomy_block,
)
from .cli_basic import (  # noqa: E402, F401
    _PACK_ID_RE,
    _SKILL_MD_STUB,
    _create_pack_skeleton,
    _effective_status,
    _eprint,
    _filtered_packs,
    _format_list_row,
    _format_status_row,
    _group_packs_by_domain,
    _handle_list,
    _handle_new,
    _handle_status,
    _handle_validate,
    _matches_taxonomy_filters,
    _pack_category,
    _pack_id_is_valid,
    _print_grouped_rows,
    _taxonomy_filters,
    _validate_pack_path,
    _with_grouped_payload,
    cmd_list,
    cmd_new,
    cmd_validate,
)
from .cli_draft import _handle_from_node  # noqa: E402, F401
from .cli_inspect import (  # noqa: E402, F401
    _INSPECT_COMPONENT_MANIFEST_NAMES,
    _find_component_manifest,
    _handle_inspect,
    _inspect_discovered_pack,
    cmd_inspect,
)

# ── Re-exports from split modules ───────────────────────────────────────────
# build_parser and _add_taxonomy_filter_args are now defined in cli_parser.
# Basic handlers (validate, new, list, status) are now defined in cli_basic.
# Inspect helpers are now defined in cli_inspect.
# Agent-index and search handlers are now defined in cli_search.
# Everything is re-exported here so that callers can import from the single
# ``astrid.core.pack.cli`` namespace.
from .cli_parser import _add_taxonomy_filter_args, build_parser  # noqa: E402, F401
from .cli_search import (  # noqa: E402, F401
    _SEARCH_FIELD_WEIGHTS,
    _handle_agent_index,
    _handle_search,
    _pack_search_text,
    _score_pack,
)

# ── Entry point ─────────────────────────────────────────────────────────────


def main(argv: Optional[list[str]] = None) -> int:
    """Entry point for ``astrid packs`` CLI.

    Args:
        argv: Command-line arguments (excluding the ``packs`` verb).
              If None, reads from sys.argv[1:].

    Returns:
        Exit code (0 on success).
    """
    if argv is None:
        argv = sys.argv[1:]

    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        # argparse exits on --help or parse errors
        return int(exc.code) if exc.code is not None else 2

    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_usage(file=sys.stderr)
        return 2

    try:
        return int(handler(args))
    except AstridError as exc:
        from astrid.core.contracts.errors import render_astrid_error

        return render_astrid_error(exc)


__all__ = [
    # Public API
    "build_parser",
    "cmd_inspect",
    "cmd_list",
    "cmd_new",
    "cmd_validate",
    "main",
    # Re-exported — used by tests that mock through the astrid.core.pack.cli path.
    "extract_trust_summary",  # imported from validate, tests access via cli
    "validate_pack",  # imported from validate, available via cli namespace
    "_PACK_ID_RE",
    "_SKILL_MD_STUB",
    "_TAXONOMY_FIELDS",
    "_INSPECT_COMPONENT_MANIFEST_NAMES",
    "_SEARCH_FIELD_WEIGHTS",
    "_add_taxonomy_filter_args",
    "_build_agent_view",
    "_build_full_inspect",
    "_create_pack_skeleton",
    "_effective_status",
    "_eprint",
    "_filtered_packs",
    "_find_component_manifest",
    "_format_list_row",
    "_format_status_row",
    "_group_packs_by_domain",
    "_handle_agent_index",
    "_handle_inspect",
    "_handle_list",
    "_handle_new",
    "_handle_search",
    "_handle_from_node",
    "_handle_status",
    "_handle_validate",
    "_inspect_discovered_pack",
    "_matches_taxonomy_filters",
    "_pack_category",
    "_pack_id_is_valid",
    "_pack_payload",
    "_pack_search_text",
    "_pack_taxonomy",
    "_print_agent_view",
    "_print_full_inspect",
    "_print_grouped_rows",
    "_print_taxonomy_block",
    "_read_stage_excerpt",
    "_scan_inspect_components",
    "_score_pack",
    "_taxonomy_filters",
    "_validate_pack_path",
    "_with_grouped_payload",
]

if __name__ == "__main__":
    raise SystemExit(main())

"""``pack from-node``: draft an H3 provider manifest from an external ComfyUI node.

The drafting rule is H3's and lives with the pack
(``astrid.packs.h3_av.shared.from_node``); this module is only the command
surface the pack CLI exposes, so core carries no H3 manifest vocabulary. The
drafter is imported inside the handler, keeping this module free of pack imports.

The draft is labelled ``draft`` and is never promoted here: promotion belongs to
the generic ``draft`` lifecycle Plan 149 ``MOD-2b`` owns, which is not in this
tree yet. ``--out`` writes the manifest for an author to edit; without it the
manifest goes to stdout.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from astrid.core.contracts.errors import AstridError

RECOVERY = 'astrid packs from-node <repo>@<commit> <Class> --input-types node.json'


def _handle_from_node(args: argparse.Namespace) -> int:
    from astrid.packs.h3_av.shared.from_node import DraftError, draft_from_node, load_input_types

    try:
        input_types, return_types, return_names = load_input_types(args.input_types)
        record = draft_from_node(args.spec, args.class_name, input_types,
                                 return_types=return_types, return_names=return_names,
                                 pack_id=args.pack_id)
    except DraftError as exc:
        raise AstridError(str(exc), code='pack.from_node.refused', field='spec',
                          recovery_command=RECOVERY) from exc
    text = yaml.safe_dump(dict(record.manifest), sort_keys=False, allow_unicode=True)
    if args.out:
        Path(args.out).write_text(text, encoding='utf-8')
        print(f'drafted {record.pack_id} ({record.status}) -> {args.out}; '
              f'it runs alone until its footprint is reviewed')
    else:
        sys.stdout.write(text)
    return 0

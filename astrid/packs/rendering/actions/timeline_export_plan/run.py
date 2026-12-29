"""Read-only Runtime timeline export planner."""
from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from astrid.pack_api import guard_canonical_entrypoint
from astrid.packs.rendering.actions.timeline_transfer_common import (
    MAX_MANIFEST_INLINE_BYTES,
    open_worker_runtime_client,
    output_root,
    read_json_file,
    run_cli,
    write_artifact,
    write_receipt,
)
from astrid.sdk.timeline_transfer import export_plan

guard_canonical_entrypoint("rendering.timeline_export_plan")


def _summary(plan: dict[str, Any], *, project: str, timeline: str) -> dict[str, Any]:
    manifest = plan.get("manifest") or {}
    plan_timeline = plan.get("timeline") or {}
    media = plan.get("media") or []
    transcripts = plan.get("transcripts") or {}
    return {
        "project": project,
        "timeline": timeline,
        "name": str(manifest.get("name") or plan_timeline.get("timeline_id") or "Timeline"),
        "media_count": len(media),
        "media_bytes": sum(int(row.get("size") or 0) for row in media if isinstance(row, dict)),
        "transcript_count": len(transcripts),
    }


def _decode_selection(raw_json: str | None, file_path: str | None) -> dict[str, Any] | None:
    """Decode the optional carried selection; absent keeps the complete-backup default."""
    if raw_json and file_path:
        raise ValueError("provide at most one of selection or selection_file")
    if file_path:
        value = read_json_file(file_path, "selection")
    elif raw_json:
        if len(raw_json.encode("utf-8")) > MAX_MANIFEST_INLINE_BYTES:
            raise ValueError(
                f"selection exceeds {MAX_MANIFEST_INLINE_BYTES} encoded bytes; pass it as selection_file"
            )
        try:
            value = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"selection must be valid JSON: {exc}") from exc
    else:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("export selection must be a JSON object with mode, extra and snapshot")
    return dict(value)


def _validate_selection(selection: Any) -> dict[str, Any] | None:
    """Reject malformed carried selections before anything is written."""
    if selection is None:
        return None
    if not isinstance(selection, Mapping):
        raise ValueError("export selection must be a mapping with mode, extra and snapshot")
    if "manifest" in selection:
        raise ValueError(
            "export selection must be the selection block from a previewed plan, "
            "not a whole plan; pass the plan's 'selection' block"
        )
    return dict(selection)


def build_export_plan_artifacts(
    client: Any,
    project: str,
    timeline: str,
    out_dir: str | Path,
    *,
    selection: Any = None,
) -> dict[str, Any]:
    """Stage the export plan for one saved timeline.

    ``selection`` is the choice reviewed at preview time: a fresh
    ``{"mode": "referenced", "extra": [...]}``, ``{"mode": "backup"}``, or the
    previous plan's ``selection`` block carrying its snapshot. A carried
    snapshot that no longer matches the saved head or a selected transcript
    refuses the plan before any artifact is written, so a rejected selection
    leaves no usable export. Omitting it keeps the complete-backup default.
    """
    carried = _validate_selection(selection)
    root = output_root(str(out_dir))
    if carried is None:
        plan = export_plan(client, project, timeline)
    else:
        plan = export_plan(client, project, timeline, selection=carried)
    summary = _summary(plan, project=project, timeline=timeline)
    plan_path, result_path = root / "plan.json", root / "result.json"
    write_artifact(plan_path, plan)
    write_artifact(result_path, summary)
    receipt_inputs: dict[str, Any] = {"project": project, "timeline": timeline}
    if carried is not None:
        effective = plan.get("selection") if isinstance(plan, Mapping) else None
        receipt_inputs["selection"] = dict(effective) if isinstance(effective, Mapping) else carried
    write_receipt(root, kind="rendering.timeline_export_plan", inputs=receipt_inputs, outputs=[
        {"name": "plan", "path": plan_path.name, "role": "result", "is_primary": True, "type": "file"},
        {"name": "result", "path": result_path.name, "role": "auxiliary", "is_primary": False, "type": "file"},
    ])
    return summary


def main(argv: list[str] | None = None) -> int:
    def _run() -> int:
        parser = argparse.ArgumentParser(description="Build a read-only timeline export plan.")
        parser.add_argument("--project", required=True)
        parser.add_argument("--timeline", required=True)
        parser.add_argument("--selection", default=None)
        parser.add_argument("--selection-file", default=None)
        parser.add_argument("--out", required=True)
        args = parser.parse_args(argv)
        selection = _decode_selection(args.selection, args.selection_file)
        client = open_worker_runtime_client()
        build_export_plan_artifacts(client, args.project, args.timeline, args.out, selection=selection)
        return 0

    return run_cli("rendering.timeline_export_plan", _run, argv)


if __name__ == "__main__":
    raise SystemExit(main())

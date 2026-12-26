"""Pack selection and launch-capture admission for the generic pack host.

``generic_host.py`` is held to a fixed line budget and a 200-line function cap
(``scripts/reshape/compare_execution_size.py``), so its selection and capture
admission live here. This module keeps the CR-3d frozen film/clip renderer-owner
admission and the portable pack capture out of the host module without changing
what the host admits or launches.

The host module imports this eagerly, so every host symbol is imported lazily
inside the functions that need it to avoid a circular import.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from astrid.core.execution.host_errors import HostError

# Capabilities whose renderer owners are named by the immutable revision
# projection rather than by an ambient pack search.
_FROZEN_RENDER_TARGETS = frozenset(
    {"rendering.render", "rendering.clip_check", "rendering.clip_copy"}
)


def _verified_project_element_keys(
    snapshot: Mapping[str, Any], task_data: Mapping[str, Any] | None,
) -> set[tuple[str, str, str, str]]:
    """Selection keys of frozen ``CARRIER`` rows that still verify as admitted project elements.

    A film clip may name a project element that travels inside the frozen
    snapshot's ``app[CARRIER]`` rather than a host-discovered filesystem pack.
    Only a row that revalidates through the scoped document-object port exempts
    its exact reference; a missing or tampered row keeps failing closed through
    ordinary discovery (``inventory`` + ``_require_renderer_origin``).
    """
    from astrid.core.element import project_packs
    from astrid.core.rendering.project_elements import selection_key, selections

    config = snapshot.get("config") if isinstance(snapshot, Mapping) else None
    if not isinstance(config, Mapping):
        return set()
    project_id = task_data.get("project_id") if isinstance(task_data, Mapping) else None
    verified: set[tuple[str, str, str, str]] = set()
    for row in selections(config):
        if not isinstance(row, Mapping):
            continue
        if project_id is not None and row.get("project") != project_id:
            continue
        ref = row.get("reference")
        try:
            project_packs.admitted_element_snapshot_descriptor(
                row["realm"], row["project"], ref, row["verified"], row["snapshot"])
            verified.add(selection_key(ref))
        except (KeyError, TypeError, ValueError):
            continue
    return verified


def _is_verified_project_element(
    element: Mapping[str, Any], verified: set[tuple[str, str, str, str]],
) -> bool:
    """Whether a film clip's ``elementRef`` names a still-verified admitted project element."""
    from astrid.core.rendering.project_elements import selection_key

    try:
        return selection_key(element) in verified
    except (KeyError, TypeError):
        return False


def selected_pack_map(host, record, *, task_data: Mapping[str, Any] | None = None) -> dict[str, dict[str, str]]:
    """M2-05 resource-selection seam: live roots for the selected dependency closure.

    Discovery owns inventory and compatibility. This construction reads only
    manifests and source trees reached by dependencies.packs from that inventory.
    Packs without actions remain eligible dependencies.
    """
    from astrid.core.execution.generic_host import _admitted_task_spec
    from astrid.core.pack.identity import pack_digest
    from astrid.core.pack.imports import validate_selected_pack_map
    from astrid.core.pack.loader import _load_manifest_payload

    if not record.definition.metadata.get("action_invocation"):
        return {}
    root = Path(str(record.definition.metadata["pack_root"])).resolve()
    inventory = getattr(host, "_pack_source_roots", {})
    selected: dict[str, dict[str, str]] = {}

    def visit(pack_id: str, pack_root: Path) -> None:
        if pack_id in selected:
            return
        selected[pack_id] = {"root": str(pack_root), "source_digest": pack_digest(pack_root)}
        payload = _load_manifest_payload(pack_root / "pack.yaml")
        for dependency in sorted(payload.get("dependencies", {}).get("packs", ())):
            dependency_root = inventory.get(dependency)
            if dependency_root is None:
                raise HostError(f"selected pack dependency {dependency!r} is unavailable")
            visit(dependency, dependency_root)

    visit(str(record.definition.metadata.get("source_pack") or root.name), root)
    render_task = record.id in _FROZEN_RENDER_TARGETS
    spec = _admitted_task_spec(task_data) if render_task and task_data is not None else {}
    inputs = spec.get("inputs")
    # Only the canonical film authority can add film owners. Plain file
    # inputs and a clip-shaped request keep their ordinary selection.
    film = (record.id == "rendering.render" and isinstance(inputs, Mapping)
            and isinstance(inputs.get("timeline_authority"), Mapping))
    if task_data is not None and (film or record.id in {"rendering.clip_check", "rendering.clip_copy"}):
        # Extra owners are named by the immutable revision projection,
        # not by a caller-supplied path or an ambient pack search.
        from astrid.core.foundation.paths import REPO_ROOT
        from astrid.core.pack.imports import _require_renderer_origin

        label = "film" if film else "clip"
        if not isinstance(inputs, Mapping):
            raise HostError(f"{label} render has no admitted inputs")
        ref = inputs.get("timeline_snapshot_ref") or spec.get("timeline_snapshot_ref")
        if not isinstance(ref, Mapping) or ref.get("source_kind") != "revision":
            raise HostError(f"{label} render requires a frozen revision reference")
        digest = ref.get("digest")
        authorized = task_data.get("input_object_ids") or task_data.get("spec", {}).get("input_object_ids", ())
        if (not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                or digest not in authorized):
            raise HostError(f"{label} snapshot is not authorized by the claim")
        data = host._client_operation("get_object")(digest[7:])
        if not isinstance(data, (bytes, bytearray)):
            data = getattr(data, "data", None)
        if not isinstance(data, (bytes, bytearray)) or hashlib.sha256(data).hexdigest() != digest[7:]:
            raise HostError(f"{label} snapshot digest mismatch")
        try:
            snapshot = json.loads(data)
            clips = snapshot["config"]["clips"]
            if not isinstance(clips, list):
                raise ValueError("clips must be an array")
            if film:
                verified_elements = _verified_project_element_keys(snapshot, task_data)
                owners = set()
                for clip in clips:
                    element = clip.get("elementRef") if isinstance(clip, Mapping) else None
                    if element is not None:
                        owner = element.get("packId") if isinstance(element, Mapping) else None
                        if not isinstance(owner, str) or not owner:
                            raise ValueError("film element has no pack owner")
                        # An admitted project element travels in the frozen
                        # CARRIER, not a discovered filesystem pack; every
                        # other owner keeps the inventory custody gate.
                        if _is_verified_project_element(element, verified_elements):
                            continue
                        owners.add(owner)
            else:
                matches = [clip for clip in clips if isinstance(clip, Mapping) and clip.get("id") == inputs.get("clip")]
                element = matches[0].get("elementRef") if len(matches) == 1 else None
                owner = element.get("packId") if isinstance(element, Mapping) else None
                if not isinstance(owner, str) or owner != inputs.get("renderer_pack"):
                    raise HostError("clip renderer owner differs from the frozen clip")
                owners = {owner}
        except (KeyError, TypeError, ValueError) as exc:
            raise HostError(f"invalid frozen {label} snapshot") from exc
        try:
            # Use the same host-owned project context as discover(); a
            # task-supplied path must not add another source authority.
            project_root = host.pack_roots[0] if host.pack_roots else REPO_ROOT
            discovered_sources = getattr(host, "_discovered_source_inventory", {})
            for owner in sorted(owners):
                owner_root = inventory.get(owner)
                if owner_root is None:
                    raise HostError(f"{label} renderer owner {owner!r} is not discovered")
                expected = (discovered_sources.get(str(owner_root), (None,))[0] if film
                            else inputs.get("renderer_pack_digest"))
                if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
                    raise HostError(f"{label} renderer requires an admitted source digest")
                _require_renderer_origin(owner_root.resolve(), owner, Path(project_root))
                visit(owner, owner_root)
                if selected[owner]["source_digest"] != expected:
                    raise HostError(f"{label} renderer source digest mismatch")
            if film:
                # The whole dependency closure must still be the inventory
                # discovery admitted, not freshly trusted edited bytes.
                for entry in selected.values():
                    expected = discovered_sources.get(entry["root"], (None,))[0]
                    if entry["source_digest"] != expected:
                        raise HostError("film renderer closure source digest mismatch")
            # Verify the full selected map now, and again through the
            # existing capture/dispatch custody gates before launch.
            validate_selected_pack_map(selected)
        except (OSError, ValueError) as exc:
            raise HostError(str(exc)) from exc
    try:
        return validate_selected_pack_map(selected, verify_digests=False)
    except (OSError, ValueError) as exc:
        raise HostError(str(exc)) from exc


def capture_render_packs(host, record, task_data: Mapping[str, Any], _terminal: dict[str, Any]):
    """Admit the selected pack closure and capture it for launch.

    Returns ``(record, captured_record, captured_pack_map,
    verified_pack_relocations, execution_source_digest, selected_generation,
    run_source_digest)``. The frozen film/clip selection is reused as the launch
    map when no portable capture ran (the Linux, live digest-fenced path).
    """
    from astrid.core.execution.generic_host import (
        PackCaptureError,
        _admitted_source_roots,
        _portable_pack_capture,
        _relocate_pack_record,
        _run_source_digest,
        _selected_pack_generation,
    )
    from astrid.core.execution.worker_admission import _source_digest_for_roots

    captured_record = None
    captured_pack_map = None
    verified_pack_relocations: dict[str, dict[str, str]] = {}
    execution_source_digest = None
    run_source_digest = None
    selected_generation = _selected_pack_generation(record)
    clip_selected = (host._selected_pack_map(record, task_data=task_data)
                     if record.id in _FROZEN_RENDER_TARGETS else None)
    if host._pack_capture is _portable_pack_capture and selected_generation is not None:
        from astrid.core.pack.identity import pack_digest

        source = selected_generation[2]
        source_roots = _admitted_source_roots(record.source_root, record.definition)
        run_source_digest = _run_source_digest(record)
        selected = clip_selected if clip_selected is not None else host._selected_pack_map(record)
        pack_id = selected_generation[0]
        expected = selected.get(pack_id, {}).get("source_digest") or pack_digest(source)
        selected_generation = _terminal["pack_captures"].enter_context(
            host._pack_capture(selected_generation, expected_digest=expected))
        snapshot = selected_generation[2]
        relocated_roots = {path: snapshot / path.relative_to(source) for path in source_roots}
        if _source_digest_for_roots(source_roots, captured_roots=relocated_roots) != run_source_digest:
            raise PackCaptureError("admitted capability source digest changed; snapshot digest mismatch")
        record = _relocate_pack_record(record, source, snapshot)
        captured_record = record
        captured_pack_map = {}
        for dependency, selection in selected.items():
            if dependency == pack_id:
                dependency_snapshot = snapshot
            else:
                dependency_record = SimpleNamespace(definition=SimpleNamespace(metadata={
                    "source_pack": dependency, "pack_root": selection["root"],
                }))
                dependency_generation = _selected_pack_generation(dependency_record)
                captured = _terminal["pack_captures"].enter_context(
                    host._pack_capture(dependency_generation, expected_digest=selection["source_digest"]))
                dependency_snapshot = captured[2]
            captured_pack_map[dependency] = {**selection, "root": str(dependency_snapshot)}
            # Only successful digest-authenticated capture grants this
            # exact relocation; ordinary selected maps grant no alias.
            verified_pack_relocations[dependency] = {
                "original_root": selection["root"],
                "root": str(dependency_snapshot),
                "source_digest": selection["source_digest"],
            }
        # Child admission uses physical roots. Receipts retain the
        # original admission digest, including legacy root labels.
        execution_source_digest = _source_digest_for_roots(
            _admitted_source_roots(record.source_root, record.definition))
    if clip_selected is not None and captured_pack_map is None:
        # Linux uses the live, digest-fenced map; the renderer's own
        # capture authenticates the exact owner bytes before execution.
        captured_pack_map = clip_selected
    return (record, captured_record, captured_pack_map, verified_pack_relocations,
            execution_source_digest, selected_generation, run_source_digest)

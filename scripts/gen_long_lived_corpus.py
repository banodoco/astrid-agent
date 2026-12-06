"""Seeded synthetic canonical long-lived corpus, shared by Plans 63 and 75.

Shape/count sources: App #397 (300/616 parent clips, 46 normal occurrences
plus three 480-second shots with 32 children, 90-second media and 30-second
source windows); Runtime tests/test_timeline_commit_film_fixture.py
(parent fade/music bed, child crossfade, transcript anchor).
No owner data, realm backup, media bytes or fabricated accepted history.
History is a property of the consuming harness, not the document.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

SEED = 6307
ROOT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "long_lived"
SPECS = [
  [
    "unsupported-declaration",
    7,
    14,
    2,
    "formulas"
  ],
  [
    "unknown-asset",
    7,
    14,
    2,
    "unknown_asset"
  ],
  [
    "mismatched-fps",
    7,
    14,
    2,
    "mismatched_fps"
  ],
  [
    "gap-after-s",
    7,
    14,
    2,
    "gap_after_s"
  ],
  [
    "half-association",
    7,
    14,
    2,
    "half_association"
  ],
  [
    "sequence-orphan",
    7,
    14,
    2,
    "sequence_orphan"
  ],
  [
    "references-07-05",
    7,
    60,
    2,
    "references",
    5
  ],
  [
    "references-07-50",
    7,
    60,
    2,
    "references",
    50
  ],
  [
    "references-30-05",
    30,
    60,
    2,
    "references",
    5
  ],
  [
    "references-30-50",
    30,
    60,
    2,
    "references",
    50
  ],
  [
    "legacy-ordering",
    7,
    14,
    2,
    "ordering"
  ],
  [
    "selection-lifecycle",
    7,
    14,
    2,
    "selection"
  ],
  [
    "film-300",
    7,
    14,
    300,
    "film"
  ],
  [
    "large-shots-616",
    49,
    188,
    616,
    "large"
  ]
]
DECLARATIONS = {"formulas", "gap_after_s", "sequence", "sequence_fit", "orphan", "on", "until"}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def encode(value):
    return (canonical(value) + "\n").encode("utf-8")


def digest(value):
    return "sha256:" + hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def image(revision, payload, **identity):
    return {"revision_id": revision, "payload": payload, "content_digest": digest(payload), **identity}


def build_document(name, shots_n, children_n, root_n, shape, declarations=0):
    fps = {"numerator": 30000, "denominator": 1001}
    media = set()
    film = shape in {"film", "large"}

    def asset(key, kind):
        object_id = digest([SEED, name, key, kind])
        media.add(object_id)
        return {"media_id": object_id, "type": kind, **({"duration": 90} if kind != "image" else {})}

    def clip(clip_id, track, asset_key, at, kind, length=1):
        row = {"id": clip_id, "clipType": "media", "track": track,
               "asset": asset_key, "at": at, "hold": length}
        if kind != "image":
            row.update({"from": 0, "to": length})
        return row

    parent_assets = {}
    parent_clips = []
    for index in range(root_n):
        kind = ("image" if index < (root_n * 25 + 50) // 100 else
                "video" if index < (root_n * 31 + 50) // 100 else "audio") if film else "image"
        key = f"root-{index:03d}"
        parent_assets[key] = asset(key, kind)
        parent_clips.append(clip(f"parent-{index:03d}", "audio" if kind == "audio" else "overlay",
                                 key, index * 2 + (SEED + index) % 2, kind))
    if shape == "half_association":
        parent_assets["half"] = {**asset("half", "image"), "generationId": "gen-1", "variantId": None}
    selection = None
    if shape == "selection":
        entry = parent_assets["root-000"]
        entry.update(generationId="generation-1", variantId="variant-1")
        identity = {"asset": "root-000", "generation_id": entry["generationId"],
                    "variant_id": entry["variantId"], "object_id": entry["media_id"]}
        # Synthetic selection inputs, not an actual Runtime receipt. Both
        # snapshots keep object/variant identity; their lifecycle advances.
        selection = {label: {**identity, "lifecycle": {"state": "available", "version": version},
                             "catalog_digest": digest([identity, version])}
                     for label, version in (("selected", 1), ("at_commit", 2))}

    tracks = [{"id": "picture", "kind": "visual"}, {"id": "overlay", "kind": "visual"},
              {"id": "audio", "kind": "audio"}]
    config = {"tracks": tracks, "clips": parent_clips, "output": {"fps": fps}}
    if shape == "ordering":
        tracks[0]["order"], tracks[1]["order"], tracks[2]["order"] = 2, 0, 1
        config["pinnedShotGroups"] = [{"id": "legacy-group", "name": "Synthetic group",
                                       "clipIds": [parent_clips[0]["id"]]}]
        parent_clips[0]["track"] = "picture"

    shots, internals, occurrences = [], [], []
    cursor = 0
    child_index = 0
    for index in range(shots_n):
        suffix = f"{index:03d}"
        shot_id = "shot-" + suffix
        shot_rev = "shot-rev-" + suffix
        internal_rev = "internal-rev-" + suffix
        large = shape == "large" and index >= shots_n - 3
        duration = 480 if large else 100 if film else 30
        count = (32 if large else 2) if shape == "large" else (
            children_n // shots_n + (index < children_n % shots_n))
        child_assets = {}
        child_tracks = [{"id": "picture", "kind": "visual"}, {"id": "audio", "kind": "audio"}]
        child_clips = []
        for offset in range(count):
            kind = ("video" if offset % 2 == 0 else "audio") if large else "image"
            key = "child-" + suffix + "-" + kind
            if key not in child_assets:
                child_assets[key] = asset(key, kind)
            row = clip(f"child-{suffix}-{offset:03d}", "audio" if kind == "audio" else "picture",
                       key, (offset // 2) * 30 if large else offset * 2 + (SEED + child_index) % 2,
                       kind, 30 if large else 1)
            if child_index < declarations:
                field = "on" if child_index % 2 == 0 else "until"
                row["app"] = {"astrid": {field: "word:missing-synthetic"}}
            child_clips.append(row)
            child_index += 1
        if index == 0:
            first = child_clips[0]
            if shape == "formulas":
                first["app"] = {"astrid": {"formulas": {"at": {"as": "clip_frame", "moment": "word:line-1:first"}}}}
                first["params"] = {"values": [{"at": 3}]}
            elif shape == "gap_after_s":
                first["app"] = {"astrid": {"gap_after_s": 1.5}}
            elif shape == "sequence_orphan":
                first["app"] = {"astrid": {"sequence": "a", "sequence_fit": {"name": "a"}}}
                child_clips[1]["app"] = {"astrid": {"orphan": True}}
            elif shape == "unknown_asset":
                first["asset"] = "missing-asset"
        internal = {"tracks": child_tracks, "clips": child_clips, "registry": {"assets": child_assets}}
        if shape == "mismatched_fps" and index == 0:
            internal["output"] = {"fps": 24}
        shot = {"name": "Synthetic " + suffix, "internal_timeline_revision_id": internal_rev,
                "items": [], "text_bindings": [], "metadata": {}}
        if film and index == 0:
            shot["metadata"]["transcript_anchor"] = {"word_id": "synthetic-word"}
        if film and index == 1:
            child_clips[0]["transition"] = {"type": "crossfade", "duration": 1}
        internals.append(image(internal_rev, internal, timeline_id="internal-" + suffix))
        shots.append(image(shot_rev, shot, shot_id=shot_id, internal_timeline_revision_id=internal_rev))
        occurrences.append({"occurrence_id": "occ-" + suffix, "shot_id": shot_id,
                            "shot_revision_id": shot_rev, "placement": {"start_ms": cursor, "track": "picture"},
                            "duration_ms": duration * 1000, "source_offset": {"start": 0, "end": duration * 1000},
                            "speed": {"numerator": 1, "denominator": 1}, "track": "picture"})
        cursor += duration * 1000
    if film:
        bed = next(row for row in parent_clips if row["track"] == "audio")
        bed["effects"] = [{"type": "fade", "duration": 1}]
    parent = image("parent-" + name, {"name": name, "config": config, "clips": parent_clips,
                                     "registry": {"assets": parent_assets}, "occurrences": occurrences})
    manifest = {
        "shots": [{key: row[key] for key in ("shot_id", "revision_id", "internal_timeline_revision_id",
                                             "content_digest")} for row in shots],
        "internal_timelines": [{key: row[key] for key in ("timeline_id", "revision_id", "content_digest")}
                               for row in internals],
        "media": [{"media_id": value, "content_digest": value} for value in sorted(media)],
        "documents": [],
    }
    return {"schema_version": 1, "project_id": "synthetic-" + name, "timeline_id": "film-" + name,
            "parent_revision": parent, "shot_revisions": shots, "internal_timeline_revisions": internals,
            "dependency_manifest": manifest}, selection


def describe(document, selection=None):
    """Measure actual stored shapes, not recipe labels."""
    parent = document["parent_revision"]["payload"]
    internals = [row["payload"] for row in document["internal_timeline_revisions"]]
    shapes = set()
    declarations = 0
    audio = set()
    for scope in [parent, *internals]:
        registry = scope["registry"]["assets"]
        for entry in registry.values():
            if ("generationId" in entry or "variantId" in entry) and not (
                    entry.get("generationId") and entry.get("variantId")):
                shapes.add("half_association")
            if entry.get("type") == "audio":
                audio.add(entry["media_id"])
        for row in scope["clips"]:
            app = row.get("app", {}).get("astrid", {})
            fields = DECLARATIONS.intersection(app)
            declarations += len(fields)
            shapes.update("legacy_" + field if field in {"on", "until"} else field for field in fields)
            if row["asset"] not in registry:
                shapes.add("unknown_asset")
    config = parent["config"]
    if any("output" in row and row["output"]["fps"] != config["output"]["fps"] for row in internals):
        shapes.add("mismatched_fps")
    order = [row.get("order", index) for index, row in enumerate(config["tracks"])]
    if order != sorted(order):
        shapes.add("track_order")
    if config.get("pinnedShotGroups"):
        shapes.add("pinned_group")
    if {row["track"] for row in parent["clips"]} & {row["track"] for row in parent["occurrences"]}:
        shapes.add("clip_on_occurrence_track")
    if len(audio) >= 50:
        shapes.add("many_audio_sources")
    if selection:
        before, after = selection["selected"], selection["at_commit"]
        identity = ("asset", "generation_id", "variant_id", "object_id")
        assert all(before[key] == after[key] for key in identity)
        assert before["lifecycle"]["version"] < after["lifecycle"]["version"]
        assert before["catalog_digest"] != after["catalog_digest"]
        entry = parent["registry"]["assets"][before["asset"]]
        assert (entry["generationId"], entry["variantId"], entry["media_id"]) == (
            before["generation_id"], before["variant_id"], before["object_id"])
        shapes.add("selection_lifecycle_advanced")
    return {"shots": len(document["shot_revisions"]), "occurrences": len(parent["occurrences"]),
            "parent_clips": len(parent["clips"]), "child_clips": sum(len(row["clips"]) for row in internals),
            "legacy_declarations": declarations, "audio_sources": len(audio), "shapes": sorted(shapes)}


def generated():
    files = {}
    cases = []
    for spec in SPECS:
        document, selection = build_document(*spec)
        path = spec[0] + ".json"
        data = encode(document)
        files[path] = data
        row = {"id": spec[0], "path": path, "sha256": hashlib.sha256(data).hexdigest(),
               **describe(document, selection)}
        if selection:
            row["selection"] = selection
        cases.append(row)
    manifest = {"schema_version": 1, "seed": SEED, "documents": cases,
                "shapes": sorted({shape for row in cases for shape in row["shapes"]})}
    files["manifest.json"] = encode(manifest)
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    files = generated()
    if args.check:
        actual = {path.name for path in ROOT.glob("*.json")}
        if actual != set(files) or any((ROOT / path).read_bytes() != data for path, data in files.items()):
            parser.exit(1, "long-lived corpus differs from its seeded generator\n")
    else:
        ROOT.mkdir(parents=True, exist_ok=True)
        for path, data in files.items():
            (ROOT / path).write_bytes(data)
    print(f"long-lived corpus: {len(files) - 1} documents")


if __name__ == "__main__":
    main()

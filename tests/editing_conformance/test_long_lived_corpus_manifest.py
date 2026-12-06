"""CC-7: one seeded, canonical, measured long-lived corpus and its shape ratchet."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from astrid.sdk.timeline.commit import bundle_from_document
from scripts import check_ratchets, gen_long_lived_corpus as corpus
from tests.editing_conformance import test_preexisting_violations_scoped as scoped

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = json.loads((corpus.ROOT / "manifest.json").read_text())
REQUIRED_SHAPES = {
    "formulas", "gap_after_s", "sequence", "sequence_fit", "orphan", "legacy_on", "legacy_until",
    "half_association", "unknown_asset", "mismatched_fps", "track_order", "pinned_group",
    "clip_on_occurrence_track", "selection_lifecycle_advanced", "many_audio_sources",
}


def test_seeded_corpus_bytes_and_inventory():
    expected = corpus.generated()
    assert {path.name for path in corpus.ROOT.glob("*.json")} == set(expected)
    assert all((corpus.ROOT / name).read_bytes() == data for name, data in expected.items())
    rows = MANIFEST["documents"]
    assert len(rows) >= 12
    assert len({row["id"] for row in rows}) == len(rows)
    assert len({row["path"] for row in rows}) == len(rows)
    assert set(MANIFEST["shapes"]) == REQUIRED_SHAPES
    assert set().union(*(set(row["shapes"]) for row in rows)) == REQUIRED_SHAPES
    assert {row["id"] for row in rows} == set(scoped.HEADS)
    assert {"unsupported-declaration", "unknown-asset", "mismatched-fps",
            "gap-after-s", "half-association"} <= set(scoped.HEADS)


@pytest.mark.parametrize("row", MANIFEST["documents"], ids=lambda row: row["id"])
def test_each_document_has_exact_shot_closure_and_measured_shapes(row):
    data = (corpus.ROOT / row["path"]).read_bytes()
    assert hashlib.sha256(data).hexdigest() == row["sha256"]
    document = json.loads(data)
    # The shipped canonical reader validates immutable payload digests, exact
    # references, closure completeness and dependency manifests.
    bundle = bundle_from_document(document)
    assert len(bundle["shots"]) == len(document["shot_revisions"]) == row["shots"] >= 7
    assert len(bundle["placements"]) == row["occurrences"] >= 7
    measured = corpus.describe(document, row.get("selection"))
    assert measured == {key: row[key] for key in measured}
    # Run the existing invariant on the same corpus in this card's focused proof.
    scoped.test_invariant_every_long_lived_head_accepts_an_unrelated_commit_and_a_duplicate(row["id"])


def test_scaling_and_film_dimensions():
    rows = {row["id"]: row for row in MANIFEST["documents"]}
    assert {(row["shots"], row["legacy_declarations"]) for name, row in rows.items()
            if name.startswith("references-")} == {(7, 5), (7, 50), (30, 5), (30, 50)}
    assert {row["child_clips"] for name, row in rows.items() if name.startswith("references-")} == {60}
    assert rows["film-300"]["parent_clips"] == 300
    assert rows["film-300"]["audio_sources"] >= 50
    assert rows["large-shots-616"]["parent_clips"] == 616
    doc = json.loads((corpus.ROOT / rows["large-shots-616"]["path"]).read_text())
    durations = [row["duration_ms"] for row in doc["parent_revision"]["payload"]["occurrences"]]
    assert durations.count(480000) == 3
    assert len(durations) == 49
    large = [row["payload"] for row in doc["internal_timeline_revisions"] if len(row["payload"]["clips"]) == 32]
    assert len(large) == 3
    for internal in large:
        assert {row["kind"] for row in internal["tracks"]} == {"visual", "audio"}
        assert all(row["to"] - row["from"] == 30 for row in internal["clips"])
        assert all(entry["duration"] == 90 for entry in internal["registry"]["assets"].values())


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True).stdout.strip()


def write_inventory(root, config, manifest):
    (root / check_ratchets.CONFIG).write_text(json.dumps(config))
    path = root / check_ratchets.MANIFEST
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest))


@pytest.fixture
def ratchet_repository(tmp_path):
    git(tmp_path, "init")
    git(tmp_path, "config", "user.email", "synthetic@example.invalid")
    git(tmp_path, "config", "user.name", "Synthetic")
    git(tmp_path, "commit", "--allow-empty", "-m", "before CC-7")
    first = git(tmp_path, "rev-parse", "HEAD")
    config = json.loads((ROOT / check_ratchets.CONFIG).read_text())
    manifest = copy.deepcopy(MANIFEST)
    write_inventory(tmp_path, config, manifest)
    assert check_ratchets.check(tmp_path, first) == first
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "baseline")
    return tmp_path, git(tmp_path, "rev-parse", "HEAD"), config, manifest


@pytest.mark.parametrize("mutation", ["unchanged", "grow", "lose", "missing", "unknown-base",
                                      "zero-base", "maximum-increase", "maximum-decrease", "shallow"])
def test_ratchet_rejects_changes_against_historical_base(ratchet_repository, mutation):
    root, base, config, manifest = ratchet_repository
    if mutation == "unknown-base":
        with pytest.raises(subprocess.CalledProcessError):
            check_ratchets.check(root, "not-a-commit")
        return
    if mutation == "zero-base":
        with pytest.raises(ValueError, match="required base is missing"):
            check_ratchets.check(root, "0" * 40)
        return
    if mutation == "shallow":
        clone = root / "shallow"
        git(root, "clone", "--depth", "1", root.as_uri(), str(clone))
        with pytest.raises(ValueError, match="merge-base history is shallow"):
            check_ratchets.check(clone, base)
        return
    if mutation.startswith("maximum-"):
        config["ratchets"]["future-count"] = {"kind": "maximum", "value": 4}
        write_inventory(root, config, manifest)
        git(root, "add", ".")
        git(root, "commit", "-m", "future ratchet")
        base = git(root, "rev-parse", "HEAD")
        config["ratchets"]["future-count"]["value"] = 5 if mutation == "maximum-increase" else 3
    elif mutation == "grow":
        manifest["documents"][0]["shapes"].append("new-shape")
        manifest["documents"][0]["shapes"].sort()
        manifest["shapes"] = sorted([*manifest["shapes"], "new-shape"])
    elif mutation == "lose":
        for row in manifest["documents"]:
            if "formulas" in row["shapes"]:
                row["shapes"].remove("formulas")
        manifest["shapes"].remove("formulas")
    elif mutation == "missing":
        config["ratchets"].pop(check_ratchets.SHAPES)
    if mutation in {"grow", "lose"}:
        # Even a simultaneous manifest + config rewrite must fail.
        config["ratchets"][check_ratchets.SHAPES]["value"] = manifest["shapes"]
    write_inventory(root, config, manifest)
    if mutation in {"unchanged", "maximum-decrease"}:
        assert check_ratchets.check(root, base) == base
    else:
        with pytest.raises(ValueError):
            check_ratchets.check(root, base)


def test_ratchet_matches_current_manifest():
    config = json.loads((ROOT / check_ratchets.CONFIG).read_text())
    inventory = check_ratchets.inventory(config, MANIFEST)
    assert set(inventory[check_ratchets.SHAPES]["value"]) == REQUIRED_SHAPES
    # Ordinary CI checks runs the actual command against its explicit event
    # base. The focused workflow has full history and can also prove it here;
    # the ordinary unit jobs intentionally have shallow checkouts.
    if os.environ.get("GITHUB_WORKFLOW") == "Focused proof":
        subprocess.run([sys.executable, "scripts/check_ratchets.py"], cwd=ROOT, check=True)

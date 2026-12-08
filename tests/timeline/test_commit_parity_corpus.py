"""PC-1: real fixture corpus and fail-closed comparison controls."""
import copy
import json
import os
from pathlib import Path

import pytest

from tests.timeline.commit_parity_corpus import (
    LEGACY_REPLY_IDS, OUTPUT_ENV, ROW_IDS, SOURCE_DISPOSITIONS, SOURCE_FAMILIES,
    CorpusMismatch, canonical, capture_fixture, compare, main,
)
from tests.timeline.test_authoring_commit_media import realm  # noqa: F401


def _write(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return path


def test_fixture_corpus(realm, tmp_path, capsys):  # noqa: F811
    corpus = capture_fixture(realm, tmp_path)
    assert tuple(row["id"] for row in corpus["rows"]) == ROW_IDS
    assert {row["outcome"] for row in corpus["rows"]} == {"accepted", "moved", "refused", "unknown"}
    assert all(row["requests"] for row in corpus["rows"])
    by_id = {row["id"]: row for row in corpus["rows"]}
    # Distinguish the four WIRE outcomes from the SDK's retained unknown state.
    # In particular, accept-then-lost-ACK is not the unavailable observation.
    wire_outcomes = set()
    for name in SOURCE_FAMILIES["all-four-wire-outcomes"]:
        response = by_id[name]["requests"][0]["response"]
        wire_outcomes.add("accepted" if response.get("receipt") else response["error"]["details"]["outcome"])
    assert wire_outcomes == {"accepted", "moved", "refused", "unavailable"}
    assert by_id["unresolved"]["requests"][0]["delivery"] == "lost"
    assert by_id["unresolved"]["requests"][0]["response"]["receipt"]["receipt_id"]
    assert by_id["unavailable"]["requests"][0]["delivery"] == "error"
    assert by_id["unavailable"]["before"]["history"] == by_id["unavailable"]["after"]["history"]
    for name in LEGACY_REPLY_IDS:
        assert by_id[name]["requests"][0]["fixture"]["id"] == name
        assert "fixture" not in by_id[name + "-retry"]["requests"][0]
    expected = _write(tmp_path / "fixture.json", corpus)
    actual = _write(tmp_path / "self.json", copy.deepcopy(corpus))
    assert main(["--compare", str(expected), str(actual)]) == 0
    assert "compare passed" in capsys.readouterr().out

    missing = copy.deepcopy(corpus)
    del missing["rows"][1]
    actual = _write(tmp_path / "missing.json", missing)
    assert main(["--compare", str(expected), str(actual)]) == 1
    assert "missing, duplicate, extra or reordered rows" in capsys.readouterr().err
    with pytest.raises(CorpusMismatch, match="missing"):
        compare(missing, missing)

    mismatch = copy.deepcopy(corpus)
    mismatch["identity"]["runtime_commit"] = "0" * 40
    actual = _write(tmp_path / "identity-mismatch.json", mismatch)
    assert main(["--compare", str(expected), str(actual)]) == 1
    assert "source identity mismatch" in capsys.readouterr().err

    changed = copy.deepcopy(corpus)
    changed["rows"][0]["requests"][0]["idempotency_key"] += "-changed"
    with pytest.raises(CorpusMismatch, match="add-only: requests mismatch"):
        compare(corpus, changed)
    assert canonical({"value": 0}) != canonical({"value": 0.0})

    print("PC-1 fixture source identity:", corpus["identity"])
    print("PC-1 fixture rows:", ", ".join(ROW_IDS))
    print("PC-1 controls: self pass; missing row and identity mismatch refused")
    print("R1.4 source families:", json.dumps(SOURCE_FAMILIES, sort_keys=True))
    print("R1.4 bounded source dispositions:", json.dumps(SOURCE_DISPOSITIONS, sort_keys=True))
    if os.environ.get(OUTPUT_ENV):
        _write(Path(os.environ[OUTPUT_ENV]), corpus)


def test_r17_minimum_has_observations_or_named_source_dispositions():
    """Guard the inventory reconciliation independently of executable row count."""
    required = {
        "fresh-add-and-duplicate-reuse", "free-edit-between-adds",
        "native-explicit-admission-combinations", "trim-both-orderings-zero-nonzero",
        "all-four-wire-outcomes", "older-no-outcome-replies", "raw-and-selected-pin-tampering",
        "unused-explicit-evidence", "two-same-actor-writers", "stale-disjoint-versus-overlap",
        "empty-stage-exact-inverse", "restart-and-exact-replay", "auth-refusal-no-writes",
        "unrelated-legacy-edit", "oversized-dry-run-1246", "detached-abi-control",
    }
    assert set(SOURCE_FAMILIES).isdisjoint(SOURCE_DISPOSITIONS)
    assert set(SOURCE_FAMILIES) | set(SOURCE_DISPOSITIONS) == required
    assert all(names and set(names) <= set(ROW_IDS) for names in SOURCE_FAMILIES.values())
    for disposition in SOURCE_DISPOSITIONS.values():
        assert set(disposition) == {"owner", "remaining", "evidence"}
        assert all(isinstance(value, str) and value.strip() for value in disposition.values())
        assert "core-orchestrator" in disposition["owner"]

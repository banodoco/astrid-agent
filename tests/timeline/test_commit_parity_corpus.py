"""PC-1: real fixture corpus and fail-closed comparison controls."""
import copy
import json
import os
from pathlib import Path

import pytest

from tests.timeline.commit_parity_corpus import (
    OUTPUT_ENV, ROW_IDS, CorpusMismatch, canonical, capture_fixture, compare, main,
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
    if os.environ.get(OUTPUT_ENV):
        _write(Path(os.environ[OUTPUT_ENV]), corpus)

"""AOT-4 (Plan 130): stage a reversible conversion.

Focused proof for the R19 card ``AOT-4`` — *"Interruption and restart. Plan the
conversion per revision with a checkpoint and a separate output location. Keep
original history and retained inputs available. Stage queue and draft checks
with a stop for unresolved work. Define writer compatibility for TE-3"* — whose
approved product half is
``plans/130-adopt-open-timeline-format/evidence/aot-4.md`` §6:

    test-only in the AOT-4a/4b/AOT-5 shape: it stages a conversion into a
    scratch root, interrupts after each persistent step on a disposable
    fixture, resumes and abandons, and asserts no duplicate history, unchanged
    original digests, no orphaned references.

Everything here is **read-only** product behaviour: the source realm is a real
in-process Runtime (``RealmStore`` + ``RuntimeService``) built by
``_source_archive`` (AOT-4a's writer and AOT-4b's reader), and the target write
path is AOT-4b's ``_Staged`` stand-in, which records the import request and
writes nothing.  The rehearsal itself is the new surface: a checkpointed
``exported → converted → imported → reopened → compared`` walk over a
**separate** output root (AOT-4 §2), resumable and abandonable (§4).

The assertions are the §3 acceptance invariants, made falsifiable rather than
asserted:

* the source realm's files, head revision/publication and history rows are
  byte-identical before and after the whole rehearsal;
* the output root is outside the served tree and holds exactly one checkpoint
  per step — no duplicate, no gap (a restart resumes, it never repeats);
* the converted identity is **distinct** (never a re-emission of the source
  digest, AOT-3 §3 refusal 3);
* every converted identity resolves through the id-remap table to a source
  identity, and every source identity is covered — no orphaned references.

No product behaviour is changed by this file.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from tests.sdk.test_aot4b_import_reopen_compare import (
    SOURCE_TIMELINE,
    TARGET_PROJECT,
    _Staged,
    _candidate,
    _canonical,
    _clean_copy,
    _compare_report,
    _normalized_candidate,
    _normalized_source,
    _remap_tables,
    _report_differences,
    _source_archive,
)

# The ordered persistent steps of one revision's rehearsal (AOT-4 §2, ``step``).
STEPS = ("exported", "converted", "imported", "reopened", "compared")


class _Killed(Exception):
    """The rehearsal process died after a checkpoint was made durable."""


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _realm_files(tmp_path: Path) -> list[tuple[str, str]]:
    """Every file under the source realm with its digest: the served tree's state."""
    root = tmp_path / "source-realm"
    if not root.exists():
        return []
    found = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            found.append((str(path.relative_to(root)), _sha256(path.read_bytes())))
    return found


def _source_head(archive) -> dict:
    """The source timeline's current head row (revision id + publication id)."""
    commits, _ = archive.service._timeline_commits()
    return commits.head(archive.project_id, SOURCE_TIMELINE)


def _source_history_rows(archive) -> list[str]:
    """The source timeline's accepted-history publication ids, in order."""
    commits, _ = archive.service._timeline_commits()
    head = commits.head(archive.project_id, SOURCE_TIMELINE)
    page = commits.history(archive.project_id, SOURCE_TIMELINE, head)
    return [row["publication_id"] for row in page["items"]]


def _write_backup(output_root: Path, realm: list[tuple[str, str]]) -> Path:
    """The verified backup of the original head and history (AOT-4 §3).

    A content-addressed manifest of every file under the source realm, written
    to the **separate** output root (never inside the served tree). Verification
    is a plain re-digest comparison, so "the backup matches" is falsifiable.
    """
    path = output_root / "backup.json"
    path.write_bytes(_canonical({"algorithm": "sha256", "entries": realm}))
    return path


def _verify_backup(backup_path: Path, realm: list[tuple[str, str]]) -> list[str]:
    """Files whose current digest differs from the backup; empty means intact."""
    recorded = dict(json.loads(backup_path.read_text())["entries"])
    current = dict(realm)
    mismatched = [name for name, digest in recorded.items() if current.get(name) != digest]
    mismatched += [name for name in current if name not in recorded]
    return sorted(mismatched)


class _Rehearsal:
    """A per-revision checkpointed conversion rehearsal over a separate output root.

    State is durable: each completed step appends one row to ``checkpoints.jsonl``
    (``fsync``'d before the step is considered done) and writes its artifacts
    under the output root.  ``kill_after`` drops the process *after* a named
    step's checkpoint is durable — the AOT-4 §4 interruption — so a later run
    resumes from the log and never repeats a completed step.
    """

    def __init__(self, archive, output_root: Path, *, kill_after: str | None = None):
        self.archive = archive
        self.output_root = Path(output_root)
        self.output_root.mkdir(parents=True, exist_ok=True)
        self.log_path = self.output_root / "checkpoints.jsonl"
        self.kill_after = kill_after

    # --- the durable, append-only checkpoint log -----------------------------

    def history(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        return [json.loads(line) for line in self.log_path.read_text().splitlines() if line.strip()]

    def steps_done(self) -> list[str]:
        return [row["step"] for row in self.history()]

    def _record(self, step: str, **fields) -> None:
        row = {"step": step, **fields}
        with self.log_path.open("a") as fh:
            fh.write(_canonical(row).decode("utf-8") + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        if self.kill_after == step:
            raise _Killed(step)

    def _artifact(self, name: str, value) -> Path:
        path = self.output_root / name
        path.write_bytes(_canonical(value))
        return path

    def _read_artifact(self, name: str):
        return json.loads((self.output_root / name).read_text())

    # --- the steps (each guarded by the checkpoint log) ----------------------

    def run(self) -> dict:
        done = set(self.steps_done())

        if "exported" not in done:
            source_bytes = self.archive.path.read_bytes()
            self._artifact("source.timeline", self.archive.timeline)
            self._record("exported", source_head_digest=_sha256(source_bytes),
                         source_revision_id=_source_head(self.archive)["revision_id"])

        if "converted" not in done:
            prepared = _candidate(self.archive, TARGET_PROJECT)
            converted = self._artifact("converted.json", prepared)
            self._record("converted", converted_digest=_sha256(converted.read_bytes()))

        if "imported" not in done:
            prepared = self._read_artifact("converted.json")
            staged = _Staged(TARGET_PROJECT)
            from astrid.sdk.timeline_import import import_timeline

            receipt = import_timeline(staged.client(), self.archive.path, TARGET_PROJECT)
            (project_id, body, key), = staged.commits
            assert project_id == TARGET_PROJECT and key
            # ``import_timeline`` mints the timeline identity when none is
            # supplied, so the accepted body is the candidate prepared again
            # for that identity (AOT-4b), not the identical pre-import bytes.
            accepted = {name: value for name, value in body.items() if name != "source"}
            assert accepted == _candidate(self.archive, TARGET_PROJECT, timeline_id=body["timeline_id"])
            self._artifact("receipt.json", receipt)
            self._artifact("committed_body.json", body)
            self._record("imported", uploads=[row["expected_digest"] for row in staged.uploads],
                         committed_digest=_sha256(_canonical(body)))

        if "reopened" not in done:
            body = self._read_artifact("committed_body.json")
            reopened = _normalized_candidate(self.archive, {k: v for k, v in body.items() if k != "source"})
            self._artifact("reopened.json", reopened)
            self._record("reopened", reopened_digest=_sha256(_canonical(reopened)))

        if "compared" not in done:
            reopened = self._read_artifact("reopened.json")
            source = _normalized_source(self.archive)
            report = _compare_report(reopened, source)
            differences = _report_differences(report)
            self._artifact("comparison.json", {"differences": differences})
            self._record("compared", differences=differences)

        return {"steps": self.steps_done(), "checkpoints": self.history()}

def _orphaned_references(prepared: dict, timeline: dict) -> set[str]:
    """Every converted identity with no remap entry back to a source identity.

    A converted occurrence or shot whose id is absent from the remap table's
    values is an orphan: the conversion minted a reference nothing points from.
    """
    shot_map, occurrence_map = _remap_tables(timeline, prepared["timeline_id"])
    valid_targets = set(shot_map.values()) | set(occurrence_map.values())
    publication = prepared["publication"]
    orphans = set()
    for row in publication["shot_revisions"]:
        if row["shot_id"] not in valid_targets:
            orphans.add(row["shot_id"])
    for row in publication["parent_composition"]["occurrences"]:
        if row["occurrence_id"] not in valid_targets:
            orphans.add(row["occurrence_id"])
    for row in publication["internal_timeline_revisions"]:
        for clip in row["payload"]["clips"]:
            if clip.get("track") not in {track["id"] for track in row["payload"]["tracks"]}:
                orphans.add(f"{row['revision_id']}:{clip.get('id')}")
    return orphans


# --- 1. the checkpointed rehearsal is resumable and never repeats a step ----


def test_rehearsal_checkpoints_each_step_and_resumes_after_interruption(tmp_path):
    """A kill after every persistent step resumes to exactly five checkpoints."""
    archive = _source_archive(tmp_path)
    service = archive.service
    try:
        output_root = tmp_path / "conversion-out"
        realm_before = _realm_files(tmp_path)
        head_before = archive.service._timeline_commits()[0].head(archive.project_id, SOURCE_TIMELINE)
        history_before = _source_history_rows(archive)

        # Interrupt after every step in turn; each partial run is resumable.
        for kill_after in STEPS:
            rehearsal = _Rehearsal(archive, output_root / kill_after, kill_after=kill_after)
            with pytest.raises(_Killed):
                rehearsal.run()
            partial = rehearsal.steps_done()
            assert partial == list(STEPS[: STEPS.index(kill_after) + 1]), (kill_after, partial)
            # A resumed run continues; it never rewrites an existing checkpoint.
            assert rehearsal.run() == {"steps": list(STEPS), "checkpoints": rehearsal.history()}
            assert rehearsal.steps_done() == list(STEPS)

        # One clean run, and re-running it is idempotent (no duplicate step).
        rehearsal = _Rehearsal(archive, output_root / "clean")
        first = rehearsal.run()
        assert first["steps"] == list(STEPS)
        assert len(first["checkpoints"]) == len(STEPS)
        assert rehearsal.run()["checkpoints"] == first["checkpoints"]

        # The comparison the rehearsal staged is exact: no differences.
        assert rehearsal.history()[-1]["differences"] == []

        # Every checkpoint is complete: one row per step, in order, no gap.
        assert [row["step"] for row in first["checkpoints"]] == list(STEPS)

        # The source realm is untouched: files, head identity and history rows.
        assert _realm_files(tmp_path) == realm_before
        assert archive.service._timeline_commits()[0].head(archive.project_id, SOURCE_TIMELINE) == head_before
        assert _source_history_rows(archive) == history_before

        # The backup taken before the rehearsal is verified: it still matches
        # the served tree exactly (AOT-4 §3 "a verified backup").
        backup = _write_backup(output_root / "clean", realm_before)
        assert json.loads(backup.read_text())["entries"] == [list(entry) for entry in realm_before]
        assert _verify_backup(backup, _realm_files(tmp_path)) == []
    finally:
        service.close()


# --- 2. the acceptance invariants of AOT-4 §3 -------------------------------


def test_conversion_keeps_the_source_and_mints_a_distinct_identity_without_orphans(tmp_path):
    """Distinct converted digest; unchanged source digests; no orphaned references."""
    archive = _source_archive(tmp_path)
    service = archive.service
    try:
        output_root = tmp_path / "conversion-out"
        # The output root is outside the served tree (it holds no realm files).
        assert not output_root.resolve().is_relative_to((tmp_path / "source-realm").resolve())

        realm_before = _realm_files(tmp_path)
        history_before = _source_history_rows(archive)

        rehearsal = _Rehearsal(archive, output_root)
        rehearsal.run()
        checkpoints = {row["step"]: row for row in rehearsal.history()}

        # Distinct converted identity: never a re-emission of the source digest.
        source_digest = checkpoints["exported"]["source_head_digest"]
        converted_digest = checkpoints["converted"]["converted_digest"]
        committed_digest = checkpoints["imported"]["committed_digest"]
        assert converted_digest != source_digest
        assert committed_digest != source_digest
        assert converted_digest != committed_digest  # the remap re-keys the body

        # The staged uploads are exactly the archive's declared media, and the
        # detached candidate is exactly what the product import accepted.
        prepared = json.loads((output_root / "converted.json").read_text())
        assert sorted(checkpoints["imported"]["uploads"]) == \
            sorted("sha256:" + row["sha256"] for row in archive.manifest["media"])
        assert set(prepared) == {"timeline_id", "name", "publication", "transcripts",
                                 "text_bindings", "differences"}

        # No orphaned references: every converted identity resolves through the
        # id-remap table, and the table covers every source identity.
        orphans = _orphaned_references(prepared, archive.timeline)
        assert orphans == set()
        shot_map, occurrence_map = _remap_tables(archive.timeline, prepared["timeline_id"])
        assert set(shot_map) == {str(row["shot_id"]) for row in archive.timeline["placements"]}
        assert {row["shot_id"] for row in prepared["publication"]["shot_revisions"]} == set(shot_map.values())

        # The original is byte-identical and its history is append-only unchanged.
        assert _realm_files(tmp_path) == realm_before
        assert _source_history_rows(archive) == history_before
        assert _remap_tables(archive.timeline, prepared["timeline_id"])[0]  # deterministic, non-empty

        # Verified backup: the manifest covers every served file and still
        # matches after the whole rehearsal; any drift is reported by name.
        backup = _write_backup(output_root, realm_before)
        assert _verify_backup(backup, _realm_files(tmp_path)) == []
        assert set(dict(realm_before)) == set(dict(_realm_files(tmp_path)))
    finally:
        service.close()


# --- 3. abandonment leaves the original usable ------------------------------


def test_abandon_after_a_checkpoint_keeps_the_original_usable(tmp_path):
    """An abandoned rehearsal leaves the source realm, head and history intact."""
    archive = _source_archive(tmp_path)
    service = archive.service
    try:
        realm_before = _realm_files(tmp_path)
        head_before = archive.service._timeline_commits()[0].head(archive.project_id, SOURCE_TIMELINE)
        history_before = _source_history_rows(archive)

        # Abandon after 'converted': the staged import never runs.
        rehearsal = _Rehearsal(archive, tmp_path / "abandoned", kill_after="converted")
        with pytest.raises(_Killed):
            rehearsal.run()
        assert rehearsal.steps_done() == ["exported", "converted"]

        # The original realm, head and history are exactly as before; nothing
        # was imported and no partial write exists in the served tree.
        assert _realm_files(tmp_path) == realm_before
        assert archive.service._timeline_commits()[0].head(archive.project_id, SOURCE_TIMELINE) == head_before
        assert _source_history_rows(archive) == history_before
        assert _verify_backup(_write_backup(tmp_path / "abandoned", realm_before),
                              _realm_files(tmp_path)) == []

        # A fresh run over the same (clean) copy still succeeds from scratch.
        fresh = _Rehearsal(archive, tmp_path / "fresh")
        assert fresh.run()["steps"] == list(STEPS)
    finally:
        service.close()

"""RT-3a - Retake becomes its own installed pack.

Pure upgrade decisions (locators, links, opt-outs, checklists, approved takes) and real group
transactions over the real host snapshot (``tests/fixtures/steerable_motion``) and the staged
Retake pack (``tests/fixtures/retake``): one publication swaps the host that embedded Retake for
one that does not and adds ``retake``; a process killed on either side of activation leaves one
complete group; a restore returns the embedded host; a recorded removal of ``retake`` survives a
repeated release; the RT-2 public call sends the same request before and after.
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.pack import retake_migration as retake
from astrid.core.pack import steerable_motion_migration as migration
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.release_manifest import install_release_manifest, verify_release_default
from astrid.core.pack.transaction import install_group, read_group, rollback_group
from astrid.sdk import shot_plan
from astrid.skills.discovery import list_extras, list_skills
from tests.helpers.retake import FIXTURE as RETAKE_SNAPSHOT
from tests.helpers.retake import RETAKE, SKILL_IDS, strip_embedded_retake
from tests.helpers.steerable_motion import FIXTURE, HOST, host_packages, install_engine_facts
from tests.integrations.test_retake_consumer import LINE, _install_worker, _redub_args, retake_126  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]
CORE_ROOT = ROOT / "astrid" / "packs"
NINE = set(SKILL_IDS)
EMBEDDED = {"steerable_motion-" + name for name in NINE}


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


def _snapshot(path: Path) -> dict[str, bytes | None]:
    return {item.relative_to(path).as_posix(): (None if item.is_dir() else item.read_bytes())
            for item in sorted(path.rglob("*"))} if path.exists() else {}


def _packs(root: Path) -> dict[str, dict[str, bytes | None]]:
    return {item.name: _snapshot(item) for item in sorted(root.iterdir())
            if item.is_dir() and not item.name.startswith(".")} if root.exists() else {}


class Source:
    """One git source: the embedded-era host and a user pack, later the switched release."""

    def __init__(self, root: Path) -> None:
        self.work = root / "work"
        self.bare = root / "source.git"
        self.work.mkdir(parents=True)
        _git(self.work, "init", "-b", "main")
        _git(self.work, "config", "user.name", "Retake Test")
        _git(self.work, "config", "user.email", "retake@example.invalid")
        shutil.copytree(FIXTURE / HOST, self.work / HOST, ignore=shutil.ignore_patterns("__pycache__"))
        folder = self.work / "user_owned"
        folder.mkdir()
        (folder / "pack.yaml").write_text(
            "schema_version: 3\nid: user_owned\nname: user_owned\nversion: 1.0.0\n"
            'pack_api: "2.0"\ndocumentation: {kind: none, reason: Fixture.}\n', encoding="utf-8")
        (folder / "payload.txt").write_text("user data\n", encoding="utf-8")
        self.commit = self._commit()
        _git(root, "clone", "--bare", str(self.work), str(self.bare))

    def _commit(self) -> str:
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-m", "fixture", "--allow-empty")
        return _git(self.work, "rev-parse", "HEAD")

    def publish(self) -> str:
        self.commit = self._commit()
        _git(self.work, "push", str(self.bare), "HEAD:refs/heads/main")
        return self.commit

    def switch_to_retake_pack(self) -> None:
        strip_embedded_retake(self.work / HOST)
        shutil.copytree(RETAKE_SNAPSHOT / RETAKE, self.work / RETAKE, ignore=shutil.ignore_patterns("__pycache__"))

    def manifest(self, ids: tuple[str, ...]) -> dict:
        return {"agent": {"sha": "fixture"}, "packs": {
            pack_id: {"repo": str(self.bare), "commit": self.commit, "digest_rule": "pack-tree-v1",
                      "digest": pack_digest(self.work / pack_id)} for pack_id in ids}}


_HOST_MODULES = {"h3", "providers", "generation"}


@pytest.fixture(autouse=True)
def _no_host_on_the_import_path(monkeypatch):
    """Install each collection as a fresh interpreter would: no earlier test's host on the path.

    The consumer suite puts a snapshot host's root on ``sys.path`` and loads its ``h3``,
    ``providers`` and ``generation`` modules; with those importable, the pack-import scan
    rightly refuses the next host as a shadow. Monkeypatch restores both afterwards.
    """
    def hosts(entry: str) -> bool:
        base = Path(entry or ".")
        return (base / "h3").is_dir() and (base / "providers").is_dir() and (base / "generation").is_dir()

    monkeypatch.setattr(sys, "path", [entry for entry in sys.path if not hosts(entry)])
    for name in [n for n in sys.modules if n.split(".")[0] in _HOST_MODULES]:
        monkeypatch.delitem(sys.modules, name)
    yield
    for name in [n for n in sys.modules if n.split(".")[0] in _HOST_MODULES]:
        del sys.modules[name]


@pytest.fixture
def venue(tmp_path):
    source = Source(tmp_path / "repository")
    root = tmp_path / "Astrid" / "packs"

    def install(manifest, **options):
        return install_release_manifest(manifest=manifest, packs_root=root, python_packages=host_packages(),
                                        core_root=CORE_ROOT, **options)

    return SimpleNamespace(source=source, root=root, install=install, tmp=tmp_path)


def _embedded_era(venue) -> dict:
    """The collection the last release leaves: the host that embeds Retake, plus a user pack."""
    manifest = venue.source.manifest((HOST,))
    venue.install(manifest)
    install_group(source=venue.source.bare.as_uri(), revision=venue.source.commit,
                  packs={"user_owned": "user_owned"}, packs_root=venue.root,
                  python_packages=host_packages(), core_root=CORE_ROOT, origin="user")
    return manifest


def _switched(venue) -> dict:
    venue.source.switch_to_retake_pack()
    venue.source.publish()
    return venue.source.manifest((HOST, RETAKE))


def _skill_ids(root: Path) -> list[str]:
    mains = list_skills(root)
    return [d.skill_id for d in [*mains, *list_extras(mains)] if "retake" in d.skill_id]


# --- pure decisions ---------------------------------------------------------------------

LEGACY_NINE = tuple("h3_av-" + name for name in SKILL_IDS)
INTERIM_NINE = tuple("steerable_motion-" + name for name in SKILL_IDS)
EMBEDDED_DOCS = ("SKILL.md", "checklist.md", "finish/SKILL.md", "materials/SKILL.md", "previs/SKILL.md",
                 "previs/playbook.md", "previs/staging.md", "setup/SKILL.md", "shots/SKILL.md",
                 "shots/shot-types.md", "story/SKILL.md", "takes/SKILL.md", "voice/SKILL.md")


def _state(**overrides):
    state = {"packs": {}, "points": {}, "origins": {}, "contributions": [], "imports": [], "resources": [],
             "selections": {"default_addons": [], "removed": []}, "opt_outs": {}, "skill_locators": {},
             "links": [], "receipts": [], "saved_effects": [], "takes": []}
    state.update(overrides)
    return state


def _embedded_state(**overrides):
    return _state(
        packs={"h3_av": {"id": "h3_av"}}, origins={"h3_av": "core"},
        skill_locators={"claude": {**{name: {"role": "retake"} for name in LEGACY_NINE}, "h3_av": {"role": "main"}}},
        links=[f"astrid/packs/h3_av/docs/retake/{name}" for name in EMBEDDED_DOCS[:3]], **overrides)


def _discovered(root: Path) -> list[str]:
    mains = list_skills(root)
    return [d.skill_id for d in [*mains, *list_extras(mains)]]


def test_the_nine_locators_migrate_to_the_nine_skills_of_the_retake_pack():
    assert tuple(retake.LEGACY_LOCATORS) == LEGACY_NINE and len(LEGACY_NINE) == 9
    assert tuple(retake.INTERIM_LOCATORS) == INTERIM_NINE
    for old, new in zip(LEGACY_NINE, SKILL_IDS):
        assert migration.translate_skill_id(old) == new
        assert migration.translate_decline_id(old) == new
    for old, new in zip(INTERIM_NINE, SKILL_IDS):
        assert migration.translate_skill_id(old) == new
    # The pack the locators now name offers each entry once.
    assert Counter(_discovered(RETAKE_SNAPSHOT)) == Counter(SKILL_IDS)
    # Everything else keeps its prior translation.
    assert migration.translate_skill_id("h3_av") == "steerable_motion"
    assert migration.translate_skill_id("h3_nkd_steering-nkd") == "nkd-nkd"
    assert migration.translate_skill_id("retake") == "retake"
    assert migration.translate_skill_id("my-retake") == "my-retake"


@pytest.mark.parametrize("prefix", ["astrid/packs/h3_av/", "packs/h3_av/", "h3_av/", "steerable_motion/"])
def test_embedded_document_links_resolve_in_the_retake_pack(prefix):
    for name in EMBEDDED_DOCS:
        target = migration.translate_path(f"{prefix}docs/retake/{name}")
        assert target == f"retake/docs/{name}"
        assert (RETAKE_SNAPSHOT / target).is_file(), target
    assert migration.translate_path("astrid/packs/h3_av/docs/SKILL.md") == "steerable_motion/docs/SKILL.md"
    assert migration.translate_path("steerable_motion/docs/SKILL.md") == "steerable_motion/docs/SKILL.md"


def test_prior_access_becomes_one_retake_entry_and_a_replay_changes_nothing():
    state = _embedded_state()
    plan = migration.plan_migration(state)
    assert plan.status == "migrated"
    assert set(plan.state["skill_locators"]["claude"]) == {"steerable_motion", *SKILL_IDS}
    assert all(plan.state["skill_locators"]["claude"][name] == {"role": "retake"} for name in SKILL_IDS)
    assert set(plan.state["packs"]) == {"steerable_motion", "retake"}
    assert plan.state["origins"]["retake"] == "default"
    assert plan.state["links"] == [f"retake/docs/{name}" for name in EMBEDDED_DOCS[:3]]
    assert [a.subject for a in plan.actions if a.kind == "add_pack"] == ["retake"]
    again = migration.plan_migration(plan.state)
    assert (again.status, again.changed, again.state) == ("current", False, plan.state)
    assert migration.rollback_migration(plan) == migration.plan_migration(state).rollback
    assert migration.rollback_migration(plan)["packs"] == state["packs"]
    assert migration.rollback_migration(plan)["skill_locators"] == state["skill_locators"]


def test_interim_ids_and_an_existing_retake_entry_leave_one_entry_with_the_kept_value():
    state = _state(
        packs={"steerable_motion": {"id": "steerable_motion"}}, origins={"steerable_motion": "default"},
        skill_locators={"claude": {"steerable_motion-retake": {"role": "old"},
                                   "steerable_motion-retake-setup": {"role": "setup"},
                                   "retake": {"role": "kept"}}},
        links=["steerable_motion/docs/retake/SKILL.md"])
    plan = migration.plan_migration(state)
    assert plan.state["skill_locators"]["claude"] == {"retake": {"role": "kept"}, "retake-setup": {"role": "setup"}}
    assert plan.state["links"] == ["retake/docs/SKILL.md"]
    assert "retake" in plan.state["packs"]
    # A retake pack already installed is not replaced.
    state["packs"]["retake"] = {"id": "retake", "marker": 1}
    assert migration.plan_migration(state).state["packs"]["retake"] == {"id": "retake", "marker": 1}


def test_opt_outs_and_explicit_removal_survive_the_switch():
    opted = migration.plan_migration(_embedded_state(
        opt_outs={"claude": ["h3_av-retake-voice", "h3_nkd_steering"]}))
    assert opted.state["opt_outs"]["claude"] == ["retake-voice", "nkd"]
    assert "retake" in opted.state["packs"]

    removed = migration.plan_migration(_embedded_state(
        selections={"default_addons": [], "removed": ["h3_av"]}))
    assert removed.state["selections"]["removed"] == ["steerable_motion", "retake"]
    assert "retake" not in removed.state["packs"]
    replay = migration.plan_migration(removed.state)
    assert (replay.status, replay.changed) == ("current", False)

    declined = migration.plan_migration(_embedded_state(
        selections={"default_addons": [], "removed": ["retake"]}))
    assert "retake" not in declined.state["packs"] and declined.state["selections"]["removed"] == ["retake"]
    assert migration.translate_declines(["h3_av", "retake"]) == ["steerable_motion", "retake"]


def test_a_collection_without_retake_evidence_is_left_alone():
    state = _state(packs={"ramp": {"id": "ramp"}})
    plan = migration.plan_migration(state)
    assert plan.status == "fresh" and not plan.changed and plan.state["packs"] == {"ramp": {"id": "ramp"}}


# --- checklist documents ----------------------------------------------------------------


class FakeDocuments:
    """The public documents family over memory: ``list`` by kind and an idempotent ``create``."""

    def __init__(self, rows=(), *, lag=False, fail_list=False):
        self.rows = {row["document_id"]: dict(row) for row in rows}
        self.created = []
        self.lag = lag
        self.fail_list = fail_list
        self._hide: set[str] = set()

    def list(self, project, *, kind=None):
        if self.fail_list:
            return SimpleNamespace(ok=False, data=None)
        rows = [dict(row) for identity, row in self.rows.items()
                if identity not in self._hide and (kind is None or row["kind"] == kind)]
        self._hide.clear()
        return SimpleNamespace(ok=True, data=rows)

    def create(self, *, kind, content, project=None, document_id=None, idempotency_key=None):
        self.created.append({"kind": kind, "document_id": document_id, "key": idempotency_key})
        self.rows.setdefault(document_id, {"document_id": document_id, "kind": kind, "version": 1,
                                           "title": content.get("title") if isinstance(content, dict) else None})
        if self.lag:
            self._hide.add(document_id)
        return SimpleNamespace(ok=True, data={"document_id": document_id})


def _legacy_row(kind="h3_av.recast-checklist", identity="doc-126-checklist"):
    return {"document_id": identity, "kind": kind, "title": "Scene 12 - Retake", "version": 3}


@pytest.mark.parametrize("kind", list(retake.LEGACY_CHECKLIST_KINDS))
def test_a_legacy_checklist_is_reopened_without_the_old_pack_and_stays_as_it_was(kind):
    documents = FakeDocuments([_legacy_row(kind)])
    before = {key: dict(row) for key, row in documents.rows.items()}

    found = retake.ensure_checklist(documents, "proj-126", title="Scene 12 - Retake", content={})

    assert (found.status, found.document_id, found.kind) == ("reuse", "doc-126-checklist", kind)
    assert documents.created == [] and documents.rows == before


def test_a_new_checklist_is_written_once_under_the_retake_kind():
    documents = FakeDocuments()
    first = retake.ensure_checklist(documents, "proj-126", title="Scene 12", content={"title": "Scene 12"})
    assert (first.status, first.kind) == ("created", "retake.checklist")
    assert first.document_id == retake.checklist_document_id("proj-126", "Scene 12")
    second = retake.ensure_checklist(documents, "proj-126", title="Scene 12", content={"title": "Scene 12"})
    assert (second.status, second.document_id) == ("reuse", first.document_id)
    assert len(documents.rows) == 1 and len(documents.created) == 1


@pytest.mark.timeout(300)
def test_a_new_checklist_round_trips_through_the_real_runtime(real_runtime, monkeypatch):
    from tests.editing_conformance.test_commit_runtime_m1 import open_client
    from tests.helpers.runtime import runtime_checkout, use_runtime

    monkeypatch.setenv("ASTRID_RUNTIME_CHECKOUT", str(runtime_checkout()))
    use_runtime()
    daemon = real_runtime(authoring_profile="astrid")
    project = daemon.service.create_project({"slug": "proj-checklist", "name": "Scene 12"})["id"]
    # A display title is arbitrary text. It cannot be used as a wire idempotency key.
    title = "Scene 12: reprise / 🎬 " + "x" * 256
    identity = retake.checklist_document_id(project, title)
    with open_client(daemon) as client:
        created = retake.ensure_checklist(client.documents, project, title=title, content={"title": title})
        assert (created.status, created.document_id) == ("created", identity), created
        reopened = retake.ensure_checklist(client.documents, project, title=title, content={})
        assert (reopened.status, reopened.document_id) == ("reuse", identity)
        rows = client.documents.list(project, kind=retake.CHECKLIST_KIND)
        assert rows.ok and len(rows.data) == 1
        assert rows.data[0]["version"] == 1


def test_an_interrupted_create_replays_into_the_same_document():
    documents = FakeDocuments(lag=True)
    first = retake.ensure_checklist(documents, "proj-126", title="Scene 12", content={"title": "Scene 12"})
    # The caller died after the create; the next list does not show the row yet.
    second = retake.ensure_checklist(documents, "proj-126", title="Scene 12", content={"title": "Scene 12"})
    assert first.document_id == second.document_id
    assert len(documents.rows) == 1
    assert {call["document_id"] for call in documents.created} == {first.document_id}
    assert len({call["key"] for call in documents.created}) == 1


def test_several_checklists_are_never_guessed_between():
    new = {"document_id": "doc-new", "kind": "retake.checklist", "title": "Scene 13", "version": 1}
    documents = FakeDocuments([_legacy_row(), new])
    ambiguous = retake.ensure_checklist(documents, "proj-126", title="Scene 99", content={})
    assert ambiguous.status == "ambiguous"
    assert set(ambiguous.candidates) == {"doc-126-checklist", "doc-new"}
    assert documents.created == []
    assert retake.ensure_checklist(documents, "proj-126", title="Scene 13", content={}).document_id == "doc-new"
    assert retake.ensure_checklist(documents, "proj-126", title="x", content={},
                                   document_id="doc-126-checklist").document_id == "doc-126-checklist"
    unknown = retake.ensure_checklist(documents, "proj-126", title="x", content={}, document_id="doc-nope")
    assert unknown.status == "unknown" and documents.created == []


def test_an_unreadable_document_list_creates_nothing():
    documents = FakeDocuments(fail_list=True)
    assert retake.ensure_checklist(documents, "proj-126", title="Scene 12", content={}).status == "unknown"
    assert documents.created == [] and documents.rows == {}


# --- approved takes without a clip ------------------------------------------------------

MEDIA = "sha256:" + "1" * 64


def test_the_approved_take_without_a_clip_replays_through_the_integrated_sdk():
    record = {"version": 1, "method": ["V"], "status": "approved", "takes": [{"media": MEDIA, "covers": ["V"]}]}
    assert shot_plan.validate_plan(record, stored=True) == record
    assert shot_plan.read_plan({"payload": {"metadata": {"plan": record}}}) == record


def test_a_take_gets_a_clip_only_from_one_verified_association_and_replays_without_duplication():
    takes = [{"id": "t1", "status": "approved", "media": MEDIA, "note": "kept"}]
    clips = [{"id": "clip-a", "media": MEDIA}, {"id": "clip-b", "media": "sha256:" + "2" * 64}]

    resolved, outcomes = retake.reconcile_takes(takes, clips)
    assert resolved == [{**takes[0], "clip": "clip-a"}] and resolved[0]["status"] == "approved"
    assert [(o.status, o.clip) for o in outcomes] == [("resolved", "clip-a")]
    again, outcomes = retake.reconcile_takes(resolved, clips)
    assert again == resolved and [o.status for o in outcomes] == ["kept"]

    two = [*clips, {"id": "clip-c", "media": MEDIA}]
    unchanged, outcomes = retake.reconcile_takes(takes, two)
    assert unchanged == takes and outcomes[0].status == "ambiguous"
    assert outcomes[0].candidates == ("clip-a", "clip-c")
    assert retake.resolve_take(takes[0], "clip-c", two) == {**takes[0], "clip": "clip-c"}
    with pytest.raises(ValueError):
        retake.resolve_take(takes[0], "clip-b", two)
    with pytest.raises(ValueError):
        retake.resolve_take({**takes[0], "clip": "clip-a"}, "clip-c", two)

    unplaced, outcomes = retake.reconcile_takes(takes, [clips[1]])
    assert unplaced == takes and outcomes[0].status == "unplaced" and outcomes[0].candidates == ()
    draft = [{"id": "t2", "status": "draft", "media": MEDIA}]
    assert retake.reconcile_takes(draft, clips)[0] == draft


def test_a_take_frozen_before_the_coverage_fix_replays_cleanly_or_is_refused_clearly():
    """Owner fix 5 (#4341/7963726951): a stored take with no coverage is not silently lost or reinterpreted."""
    frozen = {"version": 1, "method": ["V"], "status": "approved", "takes": [{"media": MEDIA}]}
    assert shot_plan.validate_plan(frozen, stored=True) == frozen
    assert "approved" in shot_plan.plan_label(frozen) and "1 take" in shot_plan.plan_label(frozen)
    with pytest.raises(shot_plan.ShotPlanError) as refused:
        shot_plan.validate_plan(frozen)
    assert "V not covered by any take" in str(refused.value) and "in_progress" in str(refused.value)


# --- no private imports -----------------------------------------------------------------

_PRIVATE_ROOTS = {"steerable_motion", "h3", "h3_av", "providers", "generation"}


def _imports(path: Path) -> list[str]:
    names: list[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names += [node.module or "", *(alias.name for alias in node.names)]
    return names


def test_retake_reaches_the_generator_only_through_public_surfaces():
    files = [ROOT / "astrid" / "core" / "pack" / "retake_migration.py", *RETAKE_SNAPSHOT.rglob("*.py")]
    manifest = json.loads((RETAKE_SNAPSHOT / RETAKE / "pack.yaml").read_text(encoding="utf-8"))
    assert not [row for row in manifest["resources"] if row["kind"] == "implementation"]
    for path in files:
        for name in _imports(path):
            assert name.split(".")[0] not in _PRIVATE_ROOTS and "h3_av" not in name, (path, name)
            assert name == "__future__" or not any(part.startswith("_") for part in name.split(".")), (path, name)


# --- group transactions -----------------------------------------------------------------


def test_the_embedded_era_exposes_the_nine_skills_under_the_host(venue):
    _embedded_era(venue)
    assert set(_skill_ids(venue.root)) == EMBEDDED


@pytest.mark.timeout(300)
def test_embedded_entries_are_replaced_by_one_entry_in_one_publication(venue):
    _embedded_era(venue)
    user_before = _snapshot(venue.root / "user_owned")
    previous = read_group(venue.root)
    manifest = _switched(venue)

    venue.install(manifest)

    state = read_group(venue.root)
    assert state.revision == previous.revision + 1
    assert set(state.paths) == {HOST, RETAKE, "user_owned"}
    assert state.removals == ()
    ids = _skill_ids(venue.root)
    assert Counter(ids) == Counter(NINE), "each of the nine entries exists exactly once, under the retake pack"
    assert not EMBEDDED & set(ids)
    assert not (venue.root / HOST / "docs" / "retake").exists()
    for pack_id, pin in manifest["packs"].items():
        assert verify_release_default(venue.root / pack_id, pin)["origin"] == "default"
    assert _snapshot(venue.root / "user_owned") == user_before
    # The release applied again changes nothing.
    before = _packs(venue.root)
    venue.install(manifest)
    assert _packs(venue.root) == before


def _kill_at(venue, manifest: dict, phase: str) -> None:
    """Run the switch in a child and SIGKILL it at one named transaction seam."""
    import runtime_protocol

    runtime_root = Path(runtime_protocol.__file__).resolve().parents[1]
    home = venue.tmp / f"child-home-{phase}"
    home.mkdir()
    env = {"PATH": os.defpath, "HOME": str(home), "TMPDIR": str(venue.tmp), "PYTHONDONTWRITEBYTECODE": "1",
           "PYTHONPATH": os.pathsep.join(dict.fromkeys((str(ROOT), str(runtime_root), *filter(None, sys.path)))),
           "ASTRID_RUNTIME_CHECKOUT": str(runtime_root)}
    script = venue.tmp / f"crash-{phase}.py"
    script.write_text(textwrap.dedent("""
        import json, os, signal, sys
        from astrid.core.pack.release_manifest import install_release_manifest
        manifest, root, phase, packages, core = sys.argv[1:]
        def boundary(current):
            if current == phase:
                os.kill(os.getpid(), signal.SIGKILL)
        install_release_manifest(manifest=json.loads(manifest), packs_root=root,
            python_packages=json.loads(packages), core_root=core, boundary=boundary)
        raise AssertionError("requested boundary was not reached")
    """), encoding="utf-8")
    child = subprocess.run(
        [sys.executable, str(script), json.dumps(manifest), str(venue.root), phase,
         json.dumps(host_packages()), str(CORE_ROOT)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=240)
    assert child.returncode == -signal.SIGKILL, child.stderr.decode("utf-8", "replace")


@pytest.mark.timeout(600)
@pytest.mark.parametrize("phase", ["prepared", "before_swap"])
def test_a_crash_before_activation_leaves_the_complete_embedded_group(venue, phase):
    _embedded_era(venue)
    before = _snapshot(venue.root)
    old = read_group(venue.root)
    manifest = _switched(venue)

    _kill_at(venue, manifest, phase)

    assert read_group(venue.root).transaction_id == old.transaction_id
    assert set(read_group(venue.root).paths) == {HOST, "user_owned"}
    assert _snapshot(venue.root) == before
    assert set(_skill_ids(venue.root)) == EMBEDDED
    venue.install(manifest)
    assert set(read_group(venue.root).paths) == {HOST, RETAKE, "user_owned"}
    assert Counter(_skill_ids(venue.root)) == Counter(NINE)


@pytest.mark.timeout(600)
@pytest.mark.parametrize("phase", ["swapped", "durable"])
def test_a_crash_after_activation_exposes_the_complete_retake_group_and_converges(venue, phase):
    _embedded_era(venue)
    old = read_group(venue.root)
    manifest = _switched(venue)

    _kill_at(venue, manifest, phase)

    visible = read_group(venue.root)
    assert visible.transaction_id != old.transaction_id
    assert set(visible.paths) == {HOST, RETAKE, "user_owned"}
    assert Counter(_skill_ids(venue.root)) == Counter(NINE)
    for pack_id, pin in manifest["packs"].items():
        assert verify_release_default(venue.root / pack_id, pin)["origin"] == "default"
    venue.install(manifest)
    assert set(read_group(venue.root).paths) == {HOST, RETAKE, "user_owned"}
    assert Counter(_skill_ids(venue.root)) == Counter(NINE)


@pytest.mark.timeout(300)
def test_restore_returns_the_embedded_host_and_removes_retake_once(venue):
    _embedded_era(venue)
    old_state = read_group(venue.root)
    old_pin = read_pin(venue.root / HOST / "PIN")
    host_before = _snapshot(venue.root / HOST)
    user_before = _snapshot(venue.root / "user_owned")
    manifest = _switched(venue)
    venue.install(manifest)

    rollback_group(packs_root=venue.root, python_packages=host_packages(), core_root=CORE_ROOT)

    restored = read_group(venue.root)
    assert set(restored.paths) == set(old_state.paths)
    assert not (venue.root / RETAKE).exists()
    assert read_pin(venue.root / HOST / "PIN") == old_pin
    assert _snapshot(venue.root / HOST) == host_before
    assert _snapshot(venue.root / "user_owned") == user_before
    assert set(_skill_ids(venue.root)) == EMBEDDED
    # Forward again: still one publication and one entry each.
    venue.install(manifest)
    assert Counter(_skill_ids(venue.root)) == Counter(NINE)


@pytest.mark.timeout(300)
def test_a_recorded_removal_of_retake_survives_the_release_and_an_explicit_readd(venue):
    _embedded_era(venue)
    manifest = _switched(venue)
    venue.install(manifest)
    host_before = _snapshot(venue.root / HOST)

    install_group(source="", packs={}, packs_root=venue.root, python_packages=host_packages(),
                  core_root=CORE_ROOT, remove=(RETAKE,))
    removed = read_group(venue.root)
    assert set(removed.paths) == {HOST, "user_owned"} and removed.removals == (RETAKE,)
    assert not (venue.root / RETAKE).exists()
    assert _snapshot(venue.root / HOST) == host_before

    # The declined workflow is not brought back by the same release applied again.
    before = _packs(venue.root)
    venue.install(manifest)
    assert _packs(venue.root) == before
    assert read_group(venue.root).removals == (RETAKE,)
    assert not set(_skill_ids(venue.root))

    # An explicit install clears the removal and restores the nine entries.
    install_group(source=venue.source.bare.as_uri(), revision=venue.source.commit, packs={RETAKE: RETAKE},
                  packs_root=venue.root, python_packages=host_packages(), core_root=CORE_ROOT, origin="user")
    assert read_group(venue.root).removals == ()
    assert Counter(_skill_ids(venue.root)) == Counter(NINE)


# --- the RT-2 invocation, before and after the switch ----------------------------------



def _forget_host(root: Path) -> None:
    """Drop the host's modules and path entry, so the next collection loads its own."""
    for name in [n for n in sys.modules if n.split(".")[0] in {"h3", "providers", "generation"}
                 and str(getattr(sys.modules[n], "__file__", "") or "").startswith(str(root))]:
        del sys.modules[name]
    sys.path[:] = [entry for entry in sys.path if not entry.startswith(str(root))]


def _redub_request(root: Path, bundle: dict, monkeypatch, capsys) -> dict:
    """The RT-2 public call, dry run, against the collection installed at ``root``."""
    from astrid.core.element.registry import clear_default_registry_cache
    from astrid.core.generation import cli as generation_cli

    monkeypatch.setenv("ASTRID_PACKS_PATH", str(root))
    clear_default_registry_cache()
    try:
        install_engine_facts(root)
        worker = _install_worker(monkeypatch, bundle)
        assert generation_cli.main([*_redub_args("occ-closeup"), "--dry-run", "--json"]) == 0
        capsys.readouterr()
    finally:
        clear_default_registry_cache()
        _forget_host(root)
    assert worker.jobs == []
    return worker.requests[0]


@pytest.mark.timeout(900)
def test_the_rt2_invocation_sends_the_same_request_before_and_after_the_switch(
        venue, retake_126, monkeypatch, capsys):
    _embedded_era(venue)
    switched = venue.tmp / "switched" / "packs"
    install_release_manifest(manifest=_switched(venue), packs_root=switched,
                             python_packages=host_packages(), core_root=CORE_ROOT)

    before = _redub_request(venue.root, retake_126["bundle"], monkeypatch, capsys)
    after = _redub_request(switched, retake_126["bundle"], monkeypatch, capsys)

    assert before["prompt"] == LINE and before["media"]
    assert after == before
    assert Counter(_skill_ids(switched)) == Counter(NINE)
    assert set(_skill_ids(venue.root)) == EMBEDDED

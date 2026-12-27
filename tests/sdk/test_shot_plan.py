"""The per-shot plan (``payload.metadata.plan``): validation, set/merge/show/list, visualize labels, archive."""
from __future__ import annotations

import json
import re
import zipfile
from types import SimpleNamespace

import pytest

from astrid.sdk.contracts import DomainResult
from astrid.sdk.shot_plan import (
    ShotPlanError,
    apply_assignments,
    merge_plan,
    plan_label,
    plan_rows,
    resolve_shot,
    validate_plan,
)
from tests.sdk.test_timeline_restructure import restructure_runtime  # noqa: F401
from tests.timeline.test_audio_import_runtime import realm  # noqa: F401

LEGACY_FULL = {
    "version": 1, "on_screen": ["Morpheus"], "line": "You have two options.", "intent": "new line, real face",
    "method": ["LM", "R"], "check": "mouth follows the voice track",
    "inputs": {"references": ["sha256:" + "a" * 64], "voice": {"media": "sha256:" + "b" * 64, "range": [5.0, 8.0]},
               "masks": ["sha256:" + "c" * 64]},
    "status": "planned", "takes": [{"generation": "run-1", "media": "sha256:" + "d" * 64, "clip": "take-1", "note": "first"}],
}

FULL = {
    **LEGACY_FULL,
    "inputs": [{"media": "sha256:" + "a" * 64, "note": "Match the lighting."},
               {"media": "sha256:" + "c" * 64, "use": "mask", "note": "Isolate the face."},
               {"media": "sha256:" + "b" * 64, "use": "voice", "range": [5.0, 8.0],
                "note": "Use the original delivery."}],
}


# -- validation ------------------------------------------------------------------


def test_full_plan_validates_and_version_is_filled_in():
    assert validate_plan(FULL) == FULL
    assert validate_plan({"method": ["K"]}) == {"version": 1, "method": ["K"]}
    # A kept shot is approved without a take.
    assert validate_plan({"method": ["K"], "status": "approved"})["status"] == "approved"


@pytest.mark.parametrize("plan,message", [
    ({"methods": ["LM"]}, "unknown key(s) under plan: methods"),
    ({"method": ["LX"]}, "unknown code(s) LX"),
    ({"method": ["V", "V"]}, "lists a code twice"),
    ({"status": "done"}, "plan.status must be one of planned, in_progress, take_ready, approved"),
    ({"version": 2}, "plan.version must be 1"),
    ({"inputs": [{"media": "m", "note": "Listen.", "use": "voice", "range": [8, 5]}]},
     "seconds into the input source (not timeline time)"),
    ({"inputs": [{"use": "voice", "note": "Listen.", "range": [1, 2]}]}, "needs exactly one of"),
    ({"method": []}, "plan.method must name at least one code"),
    ({"method": ["K", "R"]}, "K (keep) stands alone"),
    ({"method": ["LM"], "status": "take_ready"}, "plan.status take_ready needs at least one take"),
    ({"method": ["LM"], "status": "approved", "takes": []}, "plan.status approved needs at least one take"),
    ({"method": ["K"], "status": "take_ready"}, "plan.status take_ready needs at least one take"),
    ({"inputs": [{"refs": []}]}, "unknown key(s) under plan.inputs[0]: refs"),
    ({"inputs": [{"from": {"shot": "x", "clip": "y"}, "note": "Match."}]},
     "plan.inputs[0].from must be {shot, take} or {shot, step}"),
    ({"takes": [{"note": "no media"}]}, "needs a generation or a media id"),
    ({"takes": [{"media": "m", "score": 3}]}, "unknown key(s) under plan.takes[0]: score"),
    ({"takes": [{"media": "m", "range": [6.5, 3.25]}]}, "plan.takes[0].range must be [start, end]"),
    ({"takes": [{"media": "m", "range": [-1, 2]}]}, "plan.takes[0].range must be [start, end]"),
    ({"takes": [{"media": "m", "range": "3.25,6.5"}]}, "plan.takes[0].range must be [start, end]"),
    ({"line": 3}, "plan.line must be a string"),
    ([], "plan must be a JSON object"),
])
def test_invalid_plans_are_refused_with_a_clear_message(plan, message):
    with pytest.raises(ShotPlanError, match=re.escape(message)):
        validate_plan(plan)


def test_take_range_is_optional_and_validated_as_seconds_into_the_take():
    plan = {"method": ["LC"], "status": "take_ready",
            "takes": [{"media": "m", "clip": "take-1", "range": [3.25, 6.5], "covers": ["LC"], "note": "LC take, new line only"}, {"media": "n", "clip": "take-2"}]}
    assert validate_plan(plan)["takes"][0]["range"] == [3.25, 6.5]
    assert "range" not in validate_plan(plan)["takes"][1]


def test_merge_keeps_other_fields_merges_inputs_unsets_and_appends_takes():
    from astrid.sdk.shot_plan import combine_patches
    ref = {"media": "r1", "note": "Match the look."}
    voice = {"media": "v", "use": "voice", "range": [1, 2], "note": "Use this delivery."}
    current = {"version": 1, "method": ["LM"], "inputs": [ref], "status": "planned"}
    merged = merge_plan(current, {"inputs": [voice], "status": "in_progress"})
    assert merged == {"version": 1, "method": ["LM"], "status": "in_progress", "inputs": [voice]}
    revised = {**voice, "range": [1, 3]}
    assert merge_plan(merged, {"inputs": [revised]})["inputs"] == [revised]
    assert "inputs" not in merge_plan(merged, unset=["inputs"])
    assert combine_patches({"inputs": [ref]}, {"inputs": [voice]}) == {"inputs": [voice]}
    taken = merge_plan(merged, {"status": "take_ready"}, add_takes=[{"generation": "g1", "clip": "take-1", "covers": ["LM"]}])
    assert merge_plan(taken, add_takes=[{"media": "m2", "clip": "take-2"}])["takes"] == [{"generation": "g1", "clip": "take-1", "covers": ["LM"]}, {"media": "m2", "clip": "take-2"}]
    assert merge_plan(merged, {"method": ["K"]}, replace=True) == {"version": 1, "method": ["K"]}
    assert current == {"version": 1, "method": ["LM"], "inputs": [{"media": "r1", "note": "Match the look."}], "status": "planned"}
    with pytest.raises(ShotPlanError, match="unknown key"):
        merge_plan(current, {"owner": "x"})
    with pytest.raises(ShotPlanError, match="cannot unset 'version'"):
        merge_plan(current, unset=["version"])


def test_set_assignments_parse_by_field():
    inputs = [{"media": "v", "range": [12.2, 16.5], "note": "Use this line."}]
    steps = [{"name": "redub", "note": "Time the new line."}]
    assert apply_assignments(["method=lm, r", "status=planned", "line=Hello, you.", "on_screen=A,B",
                              "inputs=" + json.dumps(inputs), "steps=" + json.dumps(steps)]) == {
        "method": ["LM", "R"], "status": "planned", "line": "Hello, you.", "on_screen": ["A", "B"],
        "inputs": inputs, "steps": steps}
    with pytest.raises(ShotPlanError, match="PATH one of"):
        apply_assignments(["owner=me"])
    with pytest.raises(ShotPlanError, match="--set inputs="):
        apply_assignments(["inputs.voice.range=a,b"])


def test_plan_set_cli_accepts_json_keyed_by_shot_without_positional_shot(tmp_path, capsys, monkeypatch):
    from astrid.core.cli.domain_shots import build_parser

    path = tmp_path / "plans.json"
    plans = {"film": {"method": ["K"]}, "another-shot": {"method": ["V"]}}
    path.write_text(json.dumps(plans), encoding="utf-8")
    observed = {}

    def batch(client, project, timeline, values, **kwargs):
        observed.update(client=client, project=project, timeline=timeline, values=values, kwargs=kwargs)
        return DomainResult.success({"plans": values})

    from astrid.sdk import shot_plan
    monkeypatch.setattr(shot_plan, "set_plans", batch)
    parser = build_parser(object())
    parsed = parser.parse_args(["plan", "set", "--project", "project", "--timeline", "t",
                                "--json-file", str(path), "--json"])
    assert parsed.handler(parsed) == 0
    assert observed["values"] == plans
    assert observed["project"] == "project" and observed["timeline"] == "t"
    assert json.loads(capsys.readouterr().out)["data"]["plans"] == plans


def test_rows_resolve_and_label_read_the_shot_payload_only():
    bundle = {"placements": [
        {"occurrence_id": "o2", "shot_id": "s2", "placement": {"start_ms": 5000}, "duration_ms": 3000},
        {"occurrence_id": "o1", "shot_id": "s1", "placement": {"start_ms": 0}, "duration_ms": 5000},
        {"occurrence_id": "o3", "shot_id": "s2", "placement": {"start_ms": 8000}, "duration_ms": 1000}],
        "shots": {"s1": {"payload": {"name": "Logo", "metadata": {"other": 1}}},
                  "s2": {"payload": {"name": "Morpheus MS", "metadata": {"plan": FULL, "other": 2},
                                     "text_bindings": [{"kind": "voiceover_script", "binding_id": "b"}]}}}}
    rows = plan_rows(bundle)
    assert [(r["occurrence_id"], r["shared"], r["voiceover_script"]) for r in rows] == [
        ("o1", False, False), ("o2", False, True), ("o3", True, True)]
    assert rows[0]["plan"] is None and rows[1]["plan"] == FULL
    assert resolve_shot(bundle, "s1") == "s1"
    assert resolve_shot(bundle, "o3") == "s2"
    assert resolve_shot(bundle, "Morpheus MS") == "s2"
    with pytest.raises(ShotPlanError, match="no shot 'nope'.*s1 \\(Logo\\)"):
        resolve_shot(bundle, "nope")
    assert plan_label(FULL) == 'LM+R · planned · 1 take · "You have two options."'
    assert plan_label(None) == "no plan"


def test_exact_id_wins_and_ambiguous_names_are_refused():
    bundle = {"placements": [], "shots": {
        "a": {"payload": {"name": "Same"}}, "b": {"payload": {"name": "Same"}},
        "Same": {"payload": {"name": "Other"}}, "c": {"payload": {"name": "a"}}}}
    assert resolve_shot(bundle, "Same") == "Same"      # an exact shot id beats a name
    assert resolve_shot(bundle, "a") == "a"            # ... even when another shot is named "a"
    bundle["shots"].pop("Same")
    with pytest.raises(ShotPlanError, match="shot name 'Same' is ambiguous; use a shot id: a, b"):
        resolve_shot(bundle, "Same")


def test_malformed_stored_plan_is_reported_not_crashed_on():
    from astrid.sdk.shot_plan import plan_problem
    bundle = {"placements": [
        {"occurrence_id": "o1", "shot_id": "s1", "placement": {"start_ms": 0}, "duration_ms": 1000},
        {"occurrence_id": "o2", "shot_id": "s2", "placement": {"start_ms": 1000}, "duration_ms": 1000}],
        "shots": {"s1": {"payload": {"metadata": {"plan": {"method": "LM", "status": 3}}}},
                  "s2": {"payload": {"metadata": {"plan": "not an object"}}}}}
    rows = plan_rows(bundle)
    assert [bool(row["invalid"]) for row in rows] == [True, True]
    assert all(plan_label(row["plan"]).startswith("invalid plan (") for row in rows)
    assert plan_problem(rows[1]["plan"]) == "plan must be a JSON object"
    with pytest.raises(ShotPlanError, match="stored plan is invalid.*--replace"):
        merge_plan(rows[1]["plan"], {"method": ["K"]})
    with pytest.raises(ShotPlanError, match="already invalid.*--replace"):
        merge_plan(rows[0]["plan"], {"intent": "x"})
    assert merge_plan(rows[1]["plan"], {"method": ["K"]}, replace=True) == {"version": 1, "method": ["K"]}


# -- set / merge / show / list on a real Runtime commit path -----------------------


def _run(parser, argv, capsys):
    parsed = parser.parse_args(argv)
    code = parsed.handler(parsed)
    return code, json.loads(capsys.readouterr().out)


def test_cli_sets_merges_shows_and_lists_plans_through_timeline_revisions(restructure_runtime, capsys, tmp_path,
                                                                          monkeypatch):
    from astrid.core.cli.domain_shots import build_parser
    from astrid.sdk import shot_plan
    from astrid.sdk.timeline.commit import bundle_from_document

    env = restructure_runtime
    original = shot_plan.set_plan
    monkeypatch.setattr(shot_plan, "set_plan",
                        lambda *a, **k: original(*a, **{**k, "outbox_path": tmp_path / "outbox.json"}))
    parser = build_parser(env.client)
    base = ["--project", env.project, "--timeline", "t"]
    before = bundle_from_document(env.document())
    metadata_before = before["shots"]["film"]["payload"].get("metadata")

    code, out = _run(parser, ["plan", "list", *base], capsys)
    assert code == 0 and out["data"]["unplanned"] == ["film"]

    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps({"on_screen": ["Morpheus"], "intent": "re-voice"}), encoding="utf-8")
    ref = FULL["inputs"][0]
    code, out = _run(parser, ["plan", "set", "FILM", *base, "--json-file", str(plan_file),
                              "--set", "method=LM,R", "--set", "status=planned",
                              "--set", "inputs=" + json.dumps([ref])], capsys)
    assert code == 0, out
    first_revision = out["data"]["revision_id"]
    assert out["data"]["plan"] == {"version": 1, "on_screen": ["Morpheus"], "intent": "re-voice",
                                   "method": ["LM", "R"], "status": "planned", "inputs": [ref]}

    # --set replaces the file's input list, including the voice range. Other fields survive.
    voice = FULL["inputs"][2]
    voice_file = tmp_path / "voice.json"
    voice_file.write_text(json.dumps({"inputs": [voice]}), encoding="utf-8")
    code, out = _run(parser, ["plan", "set", "film", *base, "--json-file", str(voice_file),
                              "--set", "inputs=" + json.dumps([ref, voice])], capsys)
    assert code == 0, out
    assert out["data"]["plan"]["inputs"] == [ref, voice]
    code, out = _run(parser, ["plan", "set", "occ-film", *base, "--set", "status=take_ready",
                              "--add-take", '{"generation": "run-1", "clip": "p1", "note": "first", "covers": ["LM", "R"]}'], capsys)
    assert code == 0
    assert out["data"]["plan"]["inputs"] == [ref, voice]
    assert out["data"]["plan"]["takes"] == [{"generation": "run-1", "clip": "p1", "note": "first", "covers": ["LM", "R"]}]

    # Refused before anything is committed.
    head = env.client.timelines.history(env.project, "t", limit=1).data["head"]
    code, out = _run(parser, ["plan", "set", "film", *base, "--set", "status=done"], capsys)
    assert code != 0 and "plan.status must be one of" in out["error"]["message"]
    code, out = _run(parser, ["plan", "set", "film", *base, "--json-file", str(_write(tmp_path, {"owner": 1}))], capsys)
    assert code != 0 and "unknown key(s) under plan: owner" in out["error"]["message"]
    assert env.client.timelines.history(env.project, "t", limit=1).data["head"] == head

    # The stored shot carries the plan beside its untouched metadata; earlier revisions keep theirs.
    after = bundle_from_document(env.document())
    metadata = after["shots"]["film"]["payload"]["metadata"]
    assert {k: v for k, v in metadata.items() if k != "plan"} == (metadata_before or {})
    assert metadata["plan"]["status"] == "take_ready"
    assert after["shots"]["film"]["internal_timeline"] == before["shots"]["film"]["internal_timeline"]

    code, out = _run(parser, ["plan", "show", "film", *base], capsys)
    assert code == 0 and out["data"]["plan"] == metadata["plan"]
    assert out["data"]["occurrences"] == [{"occurrence_id": "occ-film", "start": 0.0, "end": 12.0}]
    code, out = _run(parser, ["plan", "show", "film", *base, "--revision-id", first_revision], capsys)
    assert code == 0 and out["data"]["plan"]["status"] == "planned" and "takes" not in out["data"]["plan"]
    code, out = _run(parser, ["plan", "list", *base], capsys)
    assert code == 0 and out["data"]["unplanned"] == [] and out["data"]["not_approved"] == ["film"]

    assert _run(parser, ["plan", "set", "film", *base, "--set", "status=approved"], capsys)[0] == 0
    code, out = _run(parser, ["plan", "set", "film", *base, "--set", "status=approved"], capsys)
    assert code == 0 and out["data"]["unchanged"] is True  # no empty revision for a no-op
    assert _run(parser, ["plan", "list", *base], capsys)[1]["data"]["not_approved"] == []


def _write(tmp_path, value):
    path = tmp_path / "patch.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


# -- visualize labelling (structural) ----------------------------------------------


def test_visualize_shot_plans_flag_labels_each_shot_of_the_drawn_revision():
    from astrid.core.cli.domain_timelines import _visualize_add_visualize_flags
    from astrid.packs.timeline.cli_visualize import _visualized_plan_rows, shot_plan_lines
    import argparse

    parser = argparse.ArgumentParser()
    _visualize_add_visualize_flags(parser)
    assert parser.parse_args(["--shot-plans"]).shot_plans is True
    assert parser.parse_args([]).shot_plans is False

    bundle = {"placements": [
        {"occurrence_id": "o1", "shot_id": "s1", "placement": {"start_ms": 0}, "duration_ms": 5000},
        {"occurrence_id": "o2", "shot_id": "s2", "placement": {"start_ms": 5000}, "duration_ms": 3000}],
        "shots": {"s1": {"payload": {"name": "Logo"}},
                  "s2": {"payload": {"name": "Morpheus MS", "metadata": {"plan": FULL}}}}}
    calls = []

    def open_bundle(project, timeline, **kw):
        calls.append((project, timeline, kw))
        return DomainResult.success({"bundle": bundle})

    parsed = SimpleNamespace(project="p", client=SimpleNamespace(timelines=SimpleNamespace(open_bundle=open_bundle)))
    rows = _visualized_plan_rows(parsed, {"timeline_slug": "t", "revision_id": "rev-9"}, None)
    assert calls == [("p", "t", {"revision_id": "rev-9"})]
    assert [row["label"] for row in rows] == ["no plan", 'LM+R · planned · 1 take · "You have two options."']
    assert shot_plan_lines(rows) == [
        "shot plans (1 of 2 placed shots planned):",
        "    0.00–5.00s  Logo  no plan",
        '    5.00–8.00s  Morpheus MS  LM+R · planned · 1 take · "You have two options." · LM missing · R missing',
    ]


# -- archive round trip ----------------------------------------------------------------


def test_shot_plan_survives_astrid_export_and_import(tmp_path, real_runtime, capsys, monkeypatch):
    from astrid.packs.timeline import cli as timeline_cli
    from astrid.sdk import shot_plan
    from astrid.sdk.timeline import Timeline
    from astrid.sdk.timeline.capture import capture_track_create
    from astrid.sdk.timeline.commit import bundle_from_document
    from astrid.sdk.timeline_checkout import Checkout
    from tests.editing_conformance.test_commit_runtime_m1 import open_client
    from tests.helpers.runtime import runtime_checkout, use_runtime

    monkeypatch.setenv("ASTRID_RUNTIME_CHECKOUT", str(runtime_checkout()))
    use_runtime()
    daemons = [real_runtime(tmp_path / name, support_root=tmp_path / f"{name}-support", authoring_profile="astrid")
               for name in ("source-realm", "target-realm")]
    source, target = (open_client(daemon) for daemon in daemons)
    source_id = daemons[0].service.create_project({"slug": "plan-source", "name": "Plan source"})["id"]
    target_id = daemons[1].service.create_project({"slug": "plan-target", "name": "Plan target"})["id"]
    assert source.timelines.create_empty(project=source_id, timeline_id="main", name="Planned film",
                                         idempotency_key="plan-create").ok

    def opened():
        return Timeline.open(source_id, "main", client=source, outbox_path=tmp_path / "outbox.json")

    def snapshot(tl):
        return bundle_from_document(tl._runtime_document) if tl._runtime_document else tl.bundle

    tl = opened()
    tl.commit([capture_track_create(snapshot(tl), "parent", {"id": "picture", "kind": "visual"})],
              label="Picture track", key="plan-track")
    from PIL import Image
    still = tmp_path / "take.png"
    Image.new("RGB", (32, 32), "red").save(still)
    tl = opened()
    tl.commit(lambda t: t.add_shot("Morpheus MS", at=0, duration=3, track="picture", id="morpheus-ms").add(
        still, at=0, hold=3, id="take-1"), label="Take clip")
    plan = {**FULL, "takes": [{"generation": "run-1", "clip": "take-1", "note": "first"}]}
    written = shot_plan.set_plan(source, source_id, "main", "Morpheus MS", patch=plan,
                                 outbox_path=tmp_path / "outbox.json")
    assert written.ok, written.as_dict()

    archive_path = tmp_path / "film.astrid"
    parsed = timeline_cli.build_parser(source).parse_args(
        ["export", "main", "--project", source_id, "--out", str(archive_path), "--json"])
    assert parsed.handler(parsed) == 0
    capsys.readouterr()
    with zipfile.ZipFile(archive_path) as archive:
        stored = [archive.read(name).decode("utf-8") for name in archive.namelist() if name.endswith(".json")]
    assert any("mouth follows the voice track" in text for text in stored)

    parsed = timeline_cli.build_parser(target).parse_args(
        ["import", str(archive_path), "--project", target_id, "--json"])
    assert parsed.handler(parsed) == 0
    imported = json.loads(capsys.readouterr().out)["data"]["timeline_id"]
    source_bundle = Checkout.open(source_id, "main", client=source).bundle
    target_bundle = Checkout.open(target_id, imported, client=target).bundle
    source_metadata = source_bundle["shots"]["morpheus-ms"]["payload"]["metadata"]
    assert source_metadata["plan"] == plan
    rows = plan_rows(target_bundle)
    assert len(rows) == 1 and rows[0]["name"] == "Morpheus MS"
    assert rows[0]["plan"] == plan
    assert target_bundle["shots"][rows[0]["shot_id"]]["payload"]["metadata"] == source_metadata


def _other_writer(env, value):
    """Commit an unrelated parent change as a second writer would."""
    head = env.service.get_project_timeline(env.project, "t")
    current = bundle_from_document_(env)["parent"].get("opaque")
    command = {"schema_version": 1, "op": "doc.patch", "version": "1", "select": None, "args": {"changes": [
        {"op": "set", "ref": "parent", "path": ["opaque"], "before": {"state": "present", "value": current},
         "value": {"writer": value}}]}}
    body = {"api_version": 1, "project_id": env.project, "timeline_id": "t",
            "base_revision_id": head["head_revision_id"], "base_publication_id": head["head_publication_id"],
            "commands": [command], "label": f"other {value}", "merge": "fields", "reads": [],
            "steps": [{"id": "other", "label": f"other {value}", "intent": "", "tags": [], "command_ordinals": [0],
                       "patch": command["args"]["changes"]}]}
    env.send(env.project, "t", body, idempotency_key=f"other-writer-{value}")


def bundle_from_document_(env):
    from astrid.sdk.timeline.commit import bundle_from_document
    return bundle_from_document(env.document())


def test_conflict_is_reported_as_conflict_and_leaves_no_saved_edit(restructure_runtime, tmp_path, monkeypatch):
    from astrid.sdk import shot_plan
    from astrid.sdk.timeline import Timeline

    env = restructure_runtime
    outbox = tmp_path / "outbox.json"
    original_merge = shot_plan.merge_plan
    calls = {"n": 0}

    def racing_merge(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > 1:  # inside every commit attempt: someone else commits first
            _other_writer(env, calls["n"])
        return original_merge(*args, **kwargs)

    monkeypatch.setattr(shot_plan, "merge_plan", racing_merge)
    result = shot_plan.set_plan(env.client, env.project, "t", "film", patch={"method": ["V"]}, outbox_path=outbox)
    assert not result.ok and result.error.code == "conflict", result.as_dict()
    assert "run the same `timelines shots plan set` command again" in result.error.message
    assert "tl.retry" not in result.error.message
    assert result.error.details["dropped_saved_edits"]  # the saved retry copy was dropped, not left behind
    assert shot_plan.read_plan(bundle_from_document_(env)["shots"]["film"]) is None
    tl = Timeline.open(env.project, "t", client=env.client, outbox_path=outbox)
    assert tl.pending_list() == []

    # The same command, run again without a racing writer, lands.
    monkeypatch.setattr(shot_plan, "merge_plan", original_merge)
    again = shot_plan.set_plan(env.client, env.project, "t", "film", patch={"method": ["V"]}, outbox_path=outbox)
    assert again.ok, again.as_dict()
    assert shot_plan.read_plan(bundle_from_document_(env)["shots"]["film"])["method"] == ["V"]


def test_shot_removed_between_open_and_commit_is_a_clear_failure(restructure_runtime, tmp_path, monkeypatch):
    from astrid.sdk import shot_plan

    env = restructure_runtime
    original_open = shot_plan._open
    monkeypatch.setattr(shot_plan, "_open", lambda *a, **k: {
        **original_open(*a, **k), "shots": {**original_open(*a, **k)["shots"], "gone": {"payload": {"name": "Gone"}}}})
    result = shot_plan.set_plan(env.client, env.project, "t", "gone", patch={"method": ["V"]},
                                outbox_path=tmp_path / "outbox.json")
    assert not result.ok and result.error.code == "conflict"
    assert "shot gone is no longer on timeline 't'" in result.error.message
    assert "run the same `timelines shots plan set` command again" in result.error.message


def test_outcome_unknown_is_not_reported_as_nothing_committed(monkeypatch):
    from astrid.sdk import shot_plan
    from astrid.sdk.timeline import Timeline
    from astrid.sdk.timeline.sync import CommitOutcomeUnknown

    bundle = {"base_parent": {"revision_id": "r1"}, "placements": [
        {"occurrence_id": "o1", "shot_id": "s1", "placement": {"start_ms": 0}, "duration_ms": 1000}],
        "shots": {"s1": {"payload": {"name": "One"}}}}
    client = SimpleNamespace(timelines=SimpleNamespace(
        open_bundle=lambda *a, **k: DomainResult.success({"bundle": bundle})))
    seen = {}

    class Session:
        def commit(self, fn, *, label, key):
            seen["key"] = key
            raise CommitOutcomeUnknown(ConnectionError("connection reset"), key=key)

    monkeypatch.setattr(Timeline, "open", classmethod(lambda cls, *a, **k: Session()))
    result = shot_plan.set_plan(client, "p", "t", "s1", patch={"method": ["V"]}, idempotency_key="plan-key-1")
    assert not result.ok and result.error.code == "outcome_unknown"
    assert "may or may not have landed" in result.error.message
    assert "--idempotency-key plan-key-1" in result.error.message
    assert "Nothing was committed" not in result.error.message
    assert seen["key"] == "plan-key-1"

    # Without a caller key one is generated, sent, and named so the user can confirm with it.
    result = shot_plan.set_plan(client, "p", "t", "s1", patch={"method": ["V"]})
    assert seen["key"].startswith("shot-plan-") and f"--idempotency-key {seen['key']}" in result.error.message
    assert result.error.details["idempotency_key"] == seen["key"]


def test_unexpected_key_error_is_not_reported_as_conflict(monkeypatch):
    from astrid.sdk import shot_plan
    from astrid.sdk.timeline import Timeline

    bundle = {"placements": [], "shots": {"s1": {"payload": {"name": "One"}}}}
    client = SimpleNamespace(timelines=SimpleNamespace(
        open_bundle=lambda *a, **k: DomainResult.success({"bundle": bundle})))

    class Session:
        def commit(self, fn, *, label, key):
            raise KeyError("unrelated")

    monkeypatch.setattr(Timeline, "open", classmethod(lambda cls, *a, **k: Session()))
    with pytest.raises(KeyError, match="unrelated"):
        shot_plan.set_plan(client, "p", "t", "s1", patch={"method": ["V"]})


def test_input_kinds_reference_ordered_steps_and_take_output():
    steps = [{"name": "block", "note": "Set the camera."}, {"name": "finish", "note": "Grade the shot."}]
    inputs = [
        {"media": "paint", "note": "Match the palette.", "use": "look", "for": "Morpheus"},
        {"clip": "plate", "note": "Use the final frame.", "at": -1},
        {"from": {"shot": "previous", "take": "approved"}, "note": "Match the incoming light."},
        {"from": {"shot": "current", "step": "block"}, "note": "Grade this pass.", "step": "finish"},
        {"make": "A wider plate", "note": "Leave room on the right.", "step": "block"},
    ]
    plan = {"steps": steps, "inputs": inputs, "takes": [{"media": "preview", "clip": "preview-clip", "step": "block"}]}
    assert validate_plan(plan) == {"version": 1, **plan}
    replacement = [{"name": "finish", "note": "Regrade the new plate."}]
    assert merge_plan({"steps": steps}, {"steps": replacement})["steps"] == replacement
    with pytest.raises(ShotPlanError, match="unknown step 'block'"):
        merge_plan(plan, {"steps": replacement})


@pytest.mark.parametrize("plan,message", [
    ({"inputs": [{"clip": "c", "media": "m", "note": "Use once."}]}, "exactly one"),
    ({"inputs": [{"note": "Choose a plate."}]}, "exactly one"),
    ({"inputs": [{"make": "Plate"}]}, "note must be a non-empty string"),
    ({"inputs": [{"make": "Plate", "note": " "}]}, "note must be a non-empty string"),
    ({"inputs": [{"make": "Plate", "note": "Two\nlines"}]}, "note must be one line"),
    ({"inputs": [{"make": " ", "note": "Create it."}]}, "make must be a non-empty string"),
    ({"inputs": [{"from": {"shot": "s", "take": "t", "step": "a"}, "note": "Match."}]}, "{shot, take}"),
    ({"inputs": [{"from": {"shot": "s"}, "note": "Match."}]}, "{shot, take}"),
    ({"inputs": [{"from": {"shot": "", "step": "a"}, "note": "Match."}]}, "shot must be a non-empty string"),
    ({"inputs": [{"media": "m", "note": "Match.", "at": True}]}, "at must be a finite number"),
    ({"inputs": [{"clip": "c", "note": "Match.", "range": [False, 1]}]}, "range must be [start, end]"),
    ({"inputs": [{"clip": "c", "note": "Match.", "step": "missing"}]}, "unknown step 'missing'"),
    ({"takes": [{"generation": "g", "step": "missing"}]}, "unknown step 'missing'"),
    ({"steps": [{"name": "first"}]}, "note must be a non-empty string"),
    ({"steps": [{"name": "a", "note": "A"}, {"name": "a", "note": "B"}]}, "duplicates step 'a'"),
    ({"steps": [{"name": "first", "note": "A", "done": True}]}, "unknown key"),
])
def test_bad_inputs_and_step_references_are_refused(plan, message):
    with pytest.raises(ShotPlanError, match=re.escape(message)):
        validate_plan(plan)


def test_old_inputs_require_explicit_conversion():
    for stored in (True, False):
        with pytest.raises(ShotPlanError, match="timelines shots plan convert"):
            validate_plan(LEGACY_FULL, stored=stored)
    for replace in (True, False):
        with pytest.raises(ShotPlanError, match="timelines shots plan convert"):
            merge_plan(LEGACY_FULL, FULL, replace=replace)
    for path in ("inputs.references", "inputs.masks", "inputs.voice.media", "inputs.voice.range"):
        with pytest.raises(ShotPlanError, match="--set inputs="):
            apply_assignments([path + "=value"])
        with pytest.raises(ShotPlanError, match="--set inputs="):
            merge_plan(FULL, unset=[path])
    for assignment in ("inputs={}", "steps=null", "inputs=not-json"):
        with pytest.raises(ShotPlanError, match="JSON list"):
            apply_assignments([assignment])


def test_cli_converts_stored_legacy_inputs_once(restructure_runtime, tmp_path, capsys, monkeypatch):
    from astrid.core.cli.domain_shots import build_parser
    from astrid.sdk import shot_plan
    from astrid.sdk.timeline import Timeline

    env = restructure_runtime
    outbox = tmp_path / "outbox.json"
    timeline = Timeline.open(env.project, "t", client=env.client, outbox_path=outbox)

    def store_legacy(t):
        t.bundle["shots"]["film"]["payload"]["metadata"].update({"plan": LEGACY_FULL, "keep": "original"})

    old_revision = timeline.commit(store_legacy, label="Historical plan", key="old-plan")["data"]["accepted_revision_id"]
    parser = build_parser(env.client)
    args = ["--project", env.project, "--timeline", "t"]
    convert = shot_plan.convert_plan
    monkeypatch.setattr(shot_plan, "convert_plan", lambda *a, **k: convert(*a, **k, outbox_path=outbox))
    for command in (["show", "film"], ["list"], ["set", "film", "--set", "status=planned"]):
        code, result = _run(parser, ["plan", *command, *args], capsys)
        assert code != 0 and "timelines shots plan convert" in result["error"]["message"]
    calls = len(env.calls)
    code, result = _run(parser, ["plan", "convert", "occ-film", *args], capsys)
    assert code == 0, result
    legacy = LEGACY_FULL["inputs"]
    inputs = result["data"]["plan"]["inputs"]
    assert all("carried over" in entry["note"].lower() for entry in inputs)
    assert [{k: v for k, v in entry.items() if k != "note"} for entry in inputs] == [
        {"media": legacy["references"][0]}, {"media": legacy["masks"][0], "use": "mask"},
        {"media": legacy["voice"]["media"], "use": "voice", "range": legacy["voice"]["range"]}]
    expected = {**LEGACY_FULL, "inputs": inputs}
    metadata = bundle_from_document_(env)["shots"]["film"]["payload"]["metadata"]
    assert metadata == {"plan": expected, "keep": "original"}
    assert _run(parser, ["plan", "show", "film", *args], capsys)[1]["data"]["plan"] == expected
    assert _run(parser, ["plan", "list", *args], capsys)[1]["data"]["shots"][0]["plan"] == expected
    historical = shot_plan._open(env.client, env.project, "t", old_revision)
    assert shot_plan.read_plan(historical["shots"]["film"]) == LEGACY_FULL
    code, again = _run(parser, ["plan", "convert", "film", *args], capsys)
    assert code == 0 and again["data"]["unchanged"] is True
    assert again["data"]["revision_id"] == result["data"]["revision_id"] != old_revision
    assert len(env.calls) == calls + 1

    # A second writer may have read the old plan immediately before the first writer committed.
    monkeypatch.setattr(shot_plan, "_open", lambda *args: historical)
    code, raced = _run(parser, ["plan", "convert", "film", *args], capsys)
    assert code == 0 and raced["data"]["unchanged"] is True
    assert raced["data"]["plan"] == expected
    assert raced["data"]["revision_id"] == again["data"]["revision_id"]
    assert len(env.calls) == calls + 1


@pytest.mark.parametrize('separate', [False, True])
def test_shot_first_sdk_builds_plannable_media_timeline(tmp_path, realm, separate):
    import subprocess
    from PIL import Image
    from astrid.sdk.timeline import Timeline
    from astrid.sdk import shot_plan
    from astrid.sdk.shot_plan import ShotPlanError
    from astrid.sdk.timeline._common import TimelineEditError
    from tests.timeline.test_audio_import_runtime import session_for

    service, writer, candidate = realm
    project, timeline = candidate['project_id'], candidate['timeline_id']
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    client = session.client
    video, range_video, still = tmp_path / 'video.mp4', tmp_path / 'range-video.mp4', tmp_path / 'still.png'
    subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'color=red:s=32x32:r=30:d=4',
                    '-pix_fmt', 'yuv420p', str(video)], check=True)
    subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'color=blue:s=32x32:r=30:d=4',
                    '-pix_fmt', 'yuv420p', str(range_video)], check=True)
    Image.new('RGB', (32, 32), 'blue').save(still)
    outbox = tmp_path / 'outbox.json'
    tl = Timeline.open(project, timeline, client=client, outbox_path=outbox)

    def build(t):
        first = t.add_shot('Opening', at=0, duration=3, id='opening', plan={'method': ['V']})
        assert first is t.add_shot('Opening', at=0, duration=3, id='opening')
        first.add(video, at=0, id='video').trim(1, 3)
        first.add(range_video, at=2, range=(1, 2), id='range-video')

    def closing(t):
        shot = t.add_shot('Closing', at=3, duration=2, id='closing')
        shot.plan({'method': ['K'], 'status': 'approved'})
        shot.add(still, at=0, hold=2, id='still')

    if separate:
        assert tl.commit(build, label='Build opening')['status'] == 'accepted'
        result = tl.commit(closing, label='Build closing')
    else:
        def both(t):
            build(t)
            closing(t)
        result = tl.commit(both, label='Build shots')
    assert result['status'] == 'accepted'
    bundle = Timeline.open(project, timeline, client=client, outbox_path=outbox).bundle
    first = bundle['shots']['opening']['internal_timeline']['clips'][0]
    ranged = bundle['shots']['opening']['internal_timeline']['clips'][1]
    second = bundle['shots']['closing']['internal_timeline']['clips'][0]
    assert (first['at'], first['from'], first['to'], first['hold']) == (0, 1, 3, 2)
    assert (ranged['at'], ranged['from'], ranged['to'], ranged['hold']) == (2, 1, 2, 1)
    assert (second['at'], second['hold']) == (0, 2)
    assert shot_plan.read_plan(bundle['shots']['opening'])['method'] == ['V']
    assert shot_plan.read_plan(bundle['shots']['closing']) == {'version': 1, 'method': ['K'], 'status': 'approved'}
    batch = shot_plan.set_plans(client, project, timeline, {
        'Opening': {'line': 'A voice calls from the doorway.'},
        'closing': {'line': 'Hold on the empty room.'},
    }, outbox_path=outbox)
    assert batch.ok, batch.as_dict()
    updated = Timeline.open(project, timeline, client=client, outbox_path=outbox).bundle
    assert shot_plan.read_plan(updated['shots']['opening'])['line'] == 'A voice calls from the doorway.'
    assert shot_plan.read_plan(updated['shots']['closing'])['line'] == 'Hold on the empty room.'
    written = shot_plan.set_plan(client, project, timeline, 'Opening', patch={'method': ['V']}, outbox_path=outbox)
    assert written.ok, written.as_dict()
    listed = shot_plan.list_plans(client, project, timeline)
    assert listed.ok
    assert next(row for row in listed.data['shots'] if row['name'] == 'Opening')['plan']['method'] == ['V']
    tl = Timeline.open(project, timeline, client=client, outbox_path=outbox)
    with pytest.raises(TimelineEditError, match='overlaps existing occurrence'):
        tl.commit(lambda t: t.add_shot('Overlap', at=1, duration=1), label='Overlap')
    with pytest.raises(TimelineEditError, match='media ends 1000.000 ms after its shot'):
        tl.commit(lambda t: t.add_shot('Range overflow', at=5, duration=1).add(
            range_video, at=0, range=(0, 2), id='too-long'), label='Range overflow')
    with pytest.raises(ShotPlanError, match=r'unknown code\(s\) LX'):
        tl.commit(lambda t: t.add_shot('Invalid add plan', at=5, duration=1, plan={'method': ['LX']}),
                  label='Invalid plan')
    with pytest.raises(ShotPlanError, match=r'unknown code\(s\) LX'):
        tl.commit(lambda t: t.add_shot('Invalid method plan', at=5, duration=1).plan({'method': ['LX']}),
                  label='Invalid plan')


def test_shot_first_single_still_commit(tmp_path, realm):
    from PIL import Image
    from astrid.sdk.timeline import Timeline
    from tests.timeline.test_audio_import_runtime import session_for

    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    still = tmp_path / 'still.png'
    Image.new('RGB', (32, 32), 'blue').save(still)
    tl = Timeline.open(candidate['project_id'], candidate['timeline_id'], client=session.client,
                       outbox_path=tmp_path / 'outbox.json')
    result = tl.commit(lambda t: t.add_shot('Still', at=0, duration=2, id='still-shot').add(
        still, at=0, hold=2, id='still-clip'), label='Still')
    assert result['status'] == 'accepted'
    clip = tl.bundle['shots']['still-shot']['internal_timeline']['clips'][0]
    assert (clip['at'], clip['hold']) == (0, 2)


def test_reused_shot_id_on_another_timeline_names_the_id(tmp_path, realm):
    from astrid.sdk.timeline import Timeline
    from astrid.sdk.timeline.sync import CommitRefused
    from tests.timeline.test_audio_import_runtime import session_for

    service, writer, candidate = realm
    project = candidate['project_id']
    service.create_timeline(project, 'second', idempotency_key='second')
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    tl = Timeline.open(project, candidate['timeline_id'], client=session.client, outbox_path=tmp_path / 'outbox.json')
    assert tl.commit(lambda t: t.add_shot('A', at=0, duration=2, id='s01'), label='A')['status'] == 'accepted'
    other = session_for(service, writer, {'project_id': project, 'timeline_id': 'second'}, tmp_path / 'second.json')
    second = Timeline.open(project, 'second', client=other.client, outbox_path=tmp_path / 'second.json')

    def reuse(t):
        t.add_shot('B', at=0, duration=2, id='s01')
        t.add_shot('C', at=2, duration=2)

    with pytest.raises(CommitRefused, match=r"shot id\(s\) 's01' already exist; shot ids are unique across all "
                                            r"projects in this Runtime: use new ids or omit id=") as refused:
        second.commit(reuse, label='Reuse')
    assert isinstance(refused.value.__cause__, CommitRefused)
    assert refused.value.details['reason'] == 'destination_occupied'
    assert refused.value.pending_id == refused.value.__cause__.pending_id


def test_shot_still_trim_names_hold(tmp_path, realm):
    from PIL import Image
    from astrid.sdk.timeline import Timeline
    from astrid.sdk.timeline._common import TimelineEditError
    from tests.timeline.test_audio_import_runtime import session_for

    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    still = tmp_path / 'still.png'
    Image.new('RGB', (32, 32), 'blue').save(still)
    tl = Timeline.open(candidate['project_id'], candidate['timeline_id'], client=session.client,
                       outbox_path=tmp_path / 'outbox.json')
    with pytest.raises(TimelineEditError, match='still images have no source duration to trim; set its length with'):
        tl.commit(lambda t: t.add_shot('Still', at=0, duration=2, id='still-shot').add(
            still, at=0, hold=2, id='still-clip').trim(0, 1), label='Still trim')
    with pytest.raises(TimelineEditError, match=r'still images have no source duration to trim; .*hold_for'):
        tl.commit(lambda t: t.add(still, at=3, hold=2).trim(0, 1), label='Parent still trim')


def test_shot_media_rounds_only_sub_half_frame_boundary_overruns(tmp_path, realm):
    import subprocess
    from PIL import Image
    from astrid.sdk.timeline import Timeline
    from astrid.sdk.timeline._common import TimelineEditError
    from tests.timeline.test_audio_import_runtime import session_for

    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    video, still = tmp_path / 'video.mp4', tmp_path / 'still.png'
    subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'color=red:s=32x32:r=30:d=4',
                    '-pix_fmt', 'yuv420p', str(video)], check=True)
    Image.new('RGB', (32, 32), 'blue').save(still)
    tl = Timeline.open(candidate['project_id'], candidate['timeline_id'], client=session.client,
                       outbox_path=tmp_path / 'outbox.json')

    def accepted(t):
        # Realm timelines use 30 fps: 61 frames is rounded upward to 2033 ms.
        shot = t.add_shot('Rounded video', at=0, duration=61 / 30, id='rounded-video')
        shot.add(video, at=0, range=(0, 61 / 30), id='fills-shot')
        still_shot = t.add_shot('Rounded still', at=3, duration=2, id='rounded-still')
        still_shot.add(still, at=0.09, hold=2 - 0.09, id='snapped-still')

    result = tl.commit(accepted, label='Shot boundary rounding')
    assert result['status'] == 'accepted'
    video_clip = tl.bundle['shots']['rounded-video']['internal_timeline']['clips'][0]
    still_clip = tl.bundle['shots']['rounded-still']['internal_timeline']['clips'][0]
    assert video_clip['to'] == pytest.approx(2033 / 1000)
    assert still_clip['at'] == pytest.approx(0.1)
    assert still_clip['at'] + still_clip['hold'] <= 2

    with pytest.raises(TimelineEditError, match=r'media ends .* ms after its shot'):
        tl.commit(lambda t: t.add_shot('One frame over', at=6, duration=1).add(
            video, at=0, range=(0, 1 + 1 / 30), id='overrun'), label='One frame over')


def test_shot_add_trimmed_within_shot_commits(tmp_path, realm):
    import subprocess
    from astrid.sdk.timeline import Timeline
    from astrid.sdk.timeline._common import TimelineEditError
    from tests.timeline.test_audio_import_runtime import session_for

    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    video = tmp_path / 'video.mp4'
    subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'color=red:s=32x32:r=30:d=4',
                    '-pix_fmt', 'yuv420p', str(video)], check=True)
    tl = Timeline.open(candidate['project_id'], candidate['timeline_id'], client=session.client,
                       outbox_path=tmp_path / 'outbox.json')

    def build(t):
        ranged = t.add_shot('Trimmed range', at=0, duration=1, id='trimmed-range')
        ranged.add(video, at=0, range=(0, 4), id='range-trimmed').trim(0, 1)
        held = t.add_shot('Trimmed hold', at=1, duration=1, id='trimmed-hold')
        held.add(video, at=0, hold=4, id='hold-trimmed').trim(0, 0.5)

    result = tl.commit(build, label='Trim within shot')
    assert result['status'] == 'accepted'
    ranged = tl.bundle['shots']['trimmed-range']['internal_timeline']['clips'][0]
    held = tl.bundle['shots']['trimmed-hold']['internal_timeline']['clips'][0]
    assert (ranged['from'], ranged['to'], ranged['hold']) == (0, 1, 1)
    assert (held['from'], held['to'], held['hold']) == (0, 0.5, 0.5)

    with pytest.raises(TimelineEditError, match=r'media ends .* ms after its shot'):
        tl.commit(lambda t: t.add_shot('Untrimmed', at=3, duration=1, id='untrimmed').add(
            video, at=0, range=(0, 4), id='untrimmed-clip'), label='Untrimmed')


@pytest.mark.parametrize('kind', ['audio', 'image'])
def test_same_local_media_can_be_placed_twice_in_one_commit(tmp_path, realm, kind):
    import subprocess
    from PIL import Image
    from astrid.sdk.timeline import Timeline
    from tests.timeline.test_audio_import_runtime import session_for

    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    media = tmp_path / ('same.wav' if kind == 'audio' else 'same.png')
    if kind == 'audio':
        subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=1',
                        str(media)], check=True)
    else:
        Image.new('RGB', (24, 24), 'green').save(media)
    tl = Timeline.open(candidate['project_id'], candidate['timeline_id'], client=session.client,
                       outbox_path=tmp_path / 'outbox.json')

    def build(t):
        first = t.add_shot('First', at=0, duration=2, id='first')
        second = t.add_shot('Second', at=2, duration=2, id='second')
        first.add(media, at=0, hold=1, id='one')
        first.add(media, at=1, hold=1, id='two')
        second.add(media, at=0, hold=1, id='three')

    assert tl.commit(build, label='Reuse media')['status'] == 'accepted'
    updated = Timeline.open(candidate['project_id'], candidate['timeline_id'], client=session.client,
                            outbox_path=tmp_path / 'outbox.json').bundle
    clips = [clip for shot in updated['shots'].values()
             for clip in shot['internal_timeline']['clips']]
    assert len(clips) == 3
    media = {shot['internal_timeline']['registry']['assets'][clip['asset']]['media_id']
             for shot in updated['shots'].values() for clip in shot['internal_timeline']['clips']}
    assert len(media) == 1



def test_ts22_unknown_tag_is_refused_at_validation_and_merge():
    entry = {"media": "still", "note": "Use this.", "use": "unregistered"}
    with pytest.raises(ShotPlanError, match=r"plan.inputs\[0\].use.*unknown"):
        validate_plan({"inputs": [entry]})
    with pytest.raises(ShotPlanError, match=r"plan.inputs\[0\].use.*unknown"):
        merge_plan(None, {"inputs": [entry]})
    entry["use"] = "x-eyeline"
    assert validate_plan({"inputs": [entry]})["inputs"] == [entry]
    entry["use"] = "keyframe"
    assert validate_plan({"inputs": [entry]})["inputs"] == [entry]


def test_ts22_plan_list_assets_derived_from_step_scoped_inputs_and_linked_takes(monkeypatch, capsys):
    from astrid.core.cli.domain_shots import build_parser
    from astrid.sdk import shot_plan

    plan = {"version": 1, "method": ["M"], "steps": [
        {"name": "block", "note": "Block."}, {"name": "finish", "note": "Finish."}],
        "inputs": [
            {"media": "palette", "use": "look", "note": "Palette."},
            {"make": "Final matte", "use": "mask", "step": "finish", "note": "Make matte."},
            {"from": {"shot": "s", "step": "block"}, "step": "finish", "note": "Use the block."},
            {"from": {"shot": "previous", "take": "p-take"}, "note": "Match the take."}],
        "takes": []}
    previous = {"version": 1, "takes": [{"media": "previous-media", "generation": "p-take", "clip": "previous-clip"}]}
    bundle = {"shots": {"s": {"payload": {"metadata": {"plan": plan}}},
                        "previous": {"payload": {"metadata": {"plan": previous}}}},
              "placements": [{"shot_id": "s", "occurrence_id": "o", "duration_ms": 1000}]}
    monkeypatch.setattr(shot_plan, "_open", lambda *args: bundle)
    from astrid.core.timeline import use_vocabulary
    real = use_vocabulary.load_use_vocabulary
    monkeypatch.setattr(use_vocabulary, "load_use_vocabulary",
                        lambda meta=None, **kw: real(meta, packs=()))

    def checklist():
        parsed = build_parser(object()).parse_args(
            ["plan", "list", "--project", "p", "--timeline", "t", "--assets", "--json"])
        assert parsed.handler(parsed) == 0
        return json.loads(capsys.readouterr().out)["data"]["shots"][0]["assets"]

    first = checklist()
    assert [row["status"] for row in first["inputs"]] == ["have", "make", "make", "have"]
    assert first["inputs"][3]["linked_takes"] == previous["takes"]
    assert [row["status"] for row in first["steps"]] == ["ready", "waiting"]
    assert first["warnings"] == ["method M: missing start input"]
    assert "assets" not in plan and "status" not in plan["inputs"][0]
    plan["takes"].append({"media": "blocked", "clip": "block-clip", "step": "block"})
    second = checklist()
    assert [row["status"] for row in second["steps"]] == ["done", "waiting"]
    assert second["inputs"][2]["linked_takes"] == plan["takes"]
    plan["inputs"][1].pop("make")
    plan["inputs"][1]["media"] = "matte"
    assert [row["status"] for row in checklist()["steps"]] == ["done", "ready"]
    plan["takes"].append({"media": "final", "clip": "final-clip", "step": "finish"})
    assert [row["status"] for row in checklist()["steps"]] == ["done", "done"]


def test_ts22_method_and_use_warnings_are_advisory(monkeypatch):
    from astrid.core.timeline import use_vocabulary
    from astrid.packs.h3_av.shared.use_tags import REQUIRED_TAGS
    from astrid.sdk.shot_plan import asset_checklist
    real = use_vocabulary.load_use_vocabulary
    monkeypatch.setattr(use_vocabulary, "load_use_vocabulary",
                        lambda meta=None, **kw: real(meta, packs=()))
    assert REQUIRED_TAGS == {"K": (), "V": ("voice",), "LC": ("source",),
                             "LM": ("source", "mask", "voice"), "R": ("source", "mask", "look"),
                             "M": ("start",), "E": ("source",)}
    plan = validate_plan({"method": ["LC"], "inputs": [
        {"media": "clip", "use": "source", "note": "Use the source."},
        {"media": "still", "use": "keyframe", "note": "Guide."}]})
    warnings = asset_checklist({}, "s", plan)["warnings"]
    assert warnings == ["plan.inputs[0]: use 'source' asks for 'range'",
                        "plan.inputs[1]: use 'keyframe' asks for 'at'"]


@pytest.fixture
def approval_port(monkeypatch):
    """In-memory commit port: publish the callback's complete bundle only on success."""
    import copy
    from astrid.sdk.timeline import Timeline

    clips = [{"id": cid, "track": "takes", "clipType": "text", "at": 0.0, "hold": 2.0,
              "text": {"content": cid}, "params": {}, "status": "draft"} for cid in ("one", "two")]
    internal = {"tracks": [{"id": "takes", "kind": "visual", "status": "draft"}], "clips": clips}
    state = {"base_parent": {"revision_id": "r0"}, "placements": [],
             "shots": {"s": {"payload": {"metadata": {}}, "internal_timeline": internal},
                       "other": {"payload": {}, "internal_timeline": {"clips": [{"id": "elsewhere"}]}}}}
    history = []

    class Port:
        def commit(self, fn, *, label, key):
            candidate = copy.deepcopy(state)
            fn(SimpleNamespace(bundle=candidate))
            candidate["base_parent"]["revision_id"] = f"r{len(history) + 1}"
            history.append(copy.deepcopy(candidate))
            state.clear()
            state.update(candidate)
            return {"data": {"accepted_revision_id": state["base_parent"]["revision_id"]}}

    client = SimpleNamespace(timelines=SimpleNamespace(
        open_bundle=lambda *a, **k: DomainResult.success({"bundle": copy.deepcopy(state)})))
    monkeypatch.setattr(Timeline, "open", classmethod(lambda cls, *a, **k: Port()))
    return client, state, history


def test_ts17_approval_and_reapproval_export_only_selected_take(approval_port, capsys):
    from astrid.core.cli.domain_shots import build_parser
    from astrid.packs.rendering.shared.rendering_backend import _serialize_admitted_timeline
    from astrid.sdk.shot_plan import read_plan

    client, state, history = approval_port
    parser = build_parser(client)
    args = ["plan", "set", "s", "--project", "p", "--timeline", "t"]
    takes = [{"generation": "g1", "clip": "one", "covers": ["V"]},
             {"generation": "g2", "clip": "two", "covers": ["V"]}]
    code, out = _run(parser, args + ["--set", "method=V", "--set", "status=take_ready",
                                     "--add-take", json.dumps(takes[0])], capsys)
    assert code == 0, out
    code, out = _run(parser, args + ["--set", "status=approved"], capsys)
    assert code == 0, out
    assert len(history) == 2

    def witness(selected, other):
        shot = state["shots"]["s"]
        plan = read_plan(shot)
        assert plan["status"] == "approved"
        statuses = {c["id"]: c["status"] for c in shot["internal_timeline"]["clips"]}
        assert statuses == {selected: "output", other: "draft"}
        assert [c["id"] for c in _serialize_admitted_timeline(shot["internal_timeline"])["clips"]] == [selected]

    witness("one", "two")
    code, out = _run(parser, args + ["--approve-take", "two", "--add-take", json.dumps(takes[1])], capsys)
    assert code == 0, out
    assert len(history) == 3
    assert read_plan(state["shots"]["s"])["takes"] == takes
    witness("two", "one")
    assert history[1]["shots"]["s"]["internal_timeline"]["clips"][0]["status"] == "output"
    code, out = _run(parser, args + ["--approve-take", "two"], capsys)
    assert code == 0 and out["data"]["unchanged"] is True
    assert len(history) == 3


@pytest.mark.parametrize("clip,selected,message", [
    (None, None, "clip must be a non-empty string"),
    ("absent", None, "take clip 'absent' is missing"),
    ("elsewhere", None, "take clip 'elsewhere' is missing"),
    ("one", "elsewhere", "not recorded on this shot"),
])
def test_ts17_approval_refuses_missing_or_wrong_shot_clip(approval_port, clip, selected, message):
    import copy
    from astrid.sdk.shot_plan import set_plan

    client, state, history = approval_port
    before = copy.deepcopy(state)
    take = {"generation": "g1", "covers": ["V"]}
    if clip is not None:
        take["clip"] = clip
    result = set_plan(client, "p", "t", "s", patch={"method": ["V"], "status": "approved"},
                      add_takes=[take], approve_take=selected)
    assert not result.ok and message in result.error.message
    assert state == before and not history


def test_ts17_approval_refuses_ambiguous_or_incomplete_take(approval_port):
    import copy
    from astrid.sdk.shot_plan import set_plan

    client, state, history = approval_port
    takes = [{"generation": cid, "clip": cid, "covers": ["V"]} for cid in ("one", "two")]
    before = copy.deepcopy(state)
    result = set_plan(client, "p", "t", "s", patch={"method": ["V"], "status": "approved"}, add_takes=takes)
    assert not result.ok and "--approve-take" in result.error.message
    assert state == before and not history
    takes[1]["covers"] = []
    result = set_plan(client, "p", "t", "s", patch={"method": ["V"]}, add_takes=takes, approve_take="two")
    assert not result.ok and "does not cover every planned method" in result.error.message
    assert state == before and not history



def test_ts18_cli_places_previs_anchor_and_two_takes_atomically(tmp_path, realm, capsys, monkeypatch):
    """Real pinned Runtime, with CLI-only placement on a fixture shot."""
    import subprocess
    from PIL import Image
    from astrid.core.cli.domain_shots import build_parser
    from astrid.sdk.shot_plan import read_plan
    from astrid.sdk.timeline import Timeline
    from astrid.sdk.timeline.commit import bundle_from_document
    from astrid.packs.rendering.shared.rendering_backend import _serialize_admitted_timeline
    from tests.timeline.test_audio_import_runtime import session_for

    service, writer, candidate = realm
    project, timeline = candidate["project_id"], candidate["timeline_id"]
    outbox = tmp_path / "outbox.json"
    session = session_for(service, writer, candidate, outbox)
    client = session.client
    original_open = Timeline.open
    monkeypatch.setattr(Timeline, "open", classmethod(
        lambda cls, *a, **k: original_open(*a, **{**k, "outbox_path": outbox})))
    tl = Timeline.open(project, timeline, client=client)
    assert tl.commit(lambda t: t.add_shot("Opening", at=0, duration=2, id="opening"),
                     label="Fixture shot")["status"] == "accepted"

    def snapshot():
        head = writer.list_timeline_commits(project, timeline)["head"]
        doc = service._timeline_commits()[0].revision_closure(project, timeline, head["revision_id"])
        return bundle_from_document(doc)["shots"]["opening"]

    def video(name, color):
        path = tmp_path / (name + ".mp4")
        subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                        f"color={color}:s=32x32:r=30:d=3", "-pix_fmt", "yuv420p", str(path)], check=True)
        return path

    previs = video("previs", "red")
    anchor = tmp_path / "anchor.png"
    Image.new("RGB", (32, 32), "blue").save(anchor)
    parser = build_parser(client)
    args = ["--project", project, "--timeline", timeline]
    for status, path, cid, at, hold in (
            ("previs", previs, "previs-clip", "0", "2"),
            ("guide", anchor, "anchor-clip", "0.5", "1")):
        code, result = _run(parser, ["place", "Opening", *args, "--media", str(path),
                                     "--status", status, "--at", at, "--hold", hold, "--clip-id", cid], capsys)
        assert code == 0, result
        assert result["data"]["clip_id"] == cid

    def import_take(name, color):
        path = video(name, color)
        return service.import_media(project, path.read_bytes(), media_type="video/mp4",
                                    original_name=path.name, width=32, height=32, duration_seconds=3,
                                    idempotency_key=name, actor_id="author")["data"]

    first, second = import_take("take-one", "green"), import_take("take-two", "yellow")
    set_args = ["plan", "set", "opening", *args]
    first_take = {"generation": first["generation_id"], "range": [0.5, 2.5], "covers": ["M"]}
    second_take = {"media": second["asset_id"], "covers": ["M"]}
    command = [*set_args, "--set", "method=M", "--set", "status=take_ready",
               "--add-take", json.dumps(first_take), "--add-take", json.dumps(second_take),
               "--idempotency-key", "record-two-takes"]
    before = len(writer.requests)
    code, result = _run(parser, command, capsys)
    assert code == 0, result
    assert len(writer.requests) == before + 1
    shot = snapshot()
    plan = read_plan(shot)
    assert result["data"]["plan"] == plan
    take_ids = [row["clip"] for row in plan["takes"]]
    assert len(take_ids) == 2 and len(set(take_ids)) == 2
    assert plan["takes"] == [dict(first_take, clip=take_ids[0]), dict(second_take, clip=take_ids[1])]
    internal = shot["internal_timeline"]
    clips = {row["id"]: row for row in internal["clips"]}
    tracks = {row["id"]: row for row in internal["tracks"]}
    assert {cid: (clips[cid]["track"], clips[cid]["status"]) for cid in clips} == {
        "previs-clip": ("previs", "previs"), "anchor-clip": ("guide", "guide"),
        take_ids[0]: ("takes", "draft"), take_ids[1]: ("takes", "draft")}
    assert {key: tracks[key]["status"] for key in ("previs", "guide", "takes")} == {
        "previs": "previs", "guide": "guide", "takes": "draft"}
    assert (clips["anchor-clip"]["clipType"], clips["anchor-clip"]["at"], clips["anchor-clip"]["hold"]) == (
        "image", 0.5, 1)
    assert (clips[take_ids[0]]["at"], clips[take_ids[0]]["from"], clips[take_ids[0]]["to"]) == (0, 0.5, 2.5)
    assets = internal["registry"]["assets"]
    assert assets[clips[take_ids[0]]["asset"]]["media_id"] == first["asset_id"]
    assert assets[clips[take_ids[1]]["asset"]]["media_id"] == second["asset_id"]
    assert _serialize_admitted_timeline(internal)["clips"] == []

    # Runtime deliberately replays the acknowledged body. This is a second
    # transport request, not a second accepted revision.
    history = writer.list_timeline_commits(project, timeline)
    code, result = _run(parser, command, capsys)
    assert code == 0, result
    assert len(writer.requests) == before + 2
    assert writer.requests[-1] == writer.requests[-2]
    assert writer.list_timeline_commits(project, timeline) == history
    assert snapshot() == shot
    after_replay = len(writer.requests)

    # A missing explicit clip and an unmatched generation/media pair cannot
    # create a clip, take record or revision, even beside a valid new take.
    for bad in ({"generation": first["generation_id"], "clip": "missing", "covers": ["M"]},
                {"generation": first["generation_id"], "media": second["asset_id"], "covers": ["M"]}):
        code, result = _run(parser, [*set_args, "--add-take", json.dumps(first_take),
                                     "--add-take", json.dumps(bad)], capsys)
        assert code != 0, result
        assert len(writer.requests) == after_replay and snapshot() == shot
        assert writer.list_timeline_commits(project, timeline) == history

    for selected, other in (take_ids, take_ids[::-1]):
        code, result = _run(parser, [*set_args, "--approve-take", selected], capsys)
        assert code == 0, result
        internal = snapshot()["internal_timeline"]
        statuses = {row["id"]: row["status"] for row in internal["clips"]}
        assert statuses == {"previs-clip": "previs", "anchor-clip": "guide", selected: "output", other: "draft"}
        assert [row["id"] for row in _serialize_admitted_timeline(internal)["clips"]] == [selected]


def test_ts18_alternate_still_uses_native_birth_at_snapped_time(tmp_path, realm):
    from PIL import Image
    from astrid.sdk.timeline import Timeline
    from tests.timeline.test_audio_import_runtime import session_for

    service, writer, candidate = realm
    project, timeline = candidate["project_id"], candidate["timeline_id"]
    outbox = tmp_path / "outbox.json"
    session = session_for(service, writer, candidate, outbox)
    tl = Timeline.open(project, timeline, client=session.client, outbox_path=outbox)
    still = tmp_path / "still.png"
    Image.new("RGB", (32, 32), "blue").save(still)

    def build(t):
        shot = t.add_shot("Still", at=0, duration=2, id="still-shot")
        shot.add(still, at=0, hold=1, id="primary")
        shot.add(still, at=0.51, hold=1, track="alternate", id="alternate")

    assert tl.commit(build, label="Two still lanes")["status"] == "accepted"
    clips = {row["id"]: row for row in tl.bundle["shots"]["still-shot"]["internal_timeline"]["clips"]}
    assert (clips["primary"]["track"], clips["primary"]["at"], clips["primary"]["hold"]) == ("V1", 0, 1)
    assert clips["alternate"]["track"] == "alternate"
    assert clips["alternate"]["at"] == pytest.approx(round(0.51 * tl.fps) / tl.fps)
    assert clips["alternate"]["hold"] == 1
    assert "from" not in clips["alternate"] and "to" not in clips["alternate"]
    native = [c["op"] for c in writer.requests[-1]["commands"]]
    assert "placement.create" in native and "occurrence.add-media" in native



def test_ts18_new_voice_take_can_be_approved_in_its_birth_commit(tmp_path, realm, capsys, monkeypatch):
    from astrid.core.cli.domain_shots import build_parser
    from astrid.sdk.timeline import Timeline
    from astrid.sdk.shot_plan import read_plan
    from tests.timeline.test_audio_import_runtime import session_for, wav

    service, writer, candidate = realm
    project, timeline = candidate["project_id"], candidate["timeline_id"]
    outbox = tmp_path / "outbox.json"
    session = session_for(service, writer, candidate, outbox)
    client = session.client
    original_open = Timeline.open
    monkeypatch.setattr(Timeline, "open", classmethod(
        lambda cls, *a, **k: original_open(*a, **{**k, "outbox_path": outbox})))
    tl = Timeline.open(project, timeline, client=client)
    assert tl.commit(lambda t: t.add_shot("Voice", at=0, duration=2, id="voice-shot"),
                     label="Fixture shot")["status"] == "accepted"
    audio = wav(tmp_path / "voice.wav")
    imported = service.import_media(project, audio.read_bytes(), media_type="audio/wav",
                                    original_name=audio.name, duration_seconds=2,
                                    idempotency_key="voice-import", actor_id="author")["data"]
    parser = build_parser(client)
    before = len(writer.requests)
    take = {"generation": imported["generation_id"], "media": imported["asset_id"], "covers": ["V"]}
    code, result = _run(parser, ["plan", "set", "voice-shot", "--project", project, "--timeline", timeline,
                                 "--set", "method=V", "--set", "status=approved",
                                 "--add-take", json.dumps(take)], capsys)
    assert code == 0, result
    assert len(writer.requests) == before + 1
    assert "occurrence.add-media" in [row["op"] for row in writer.requests[-1]["commands"]]
    shot = Timeline.open(project, timeline, client=client).bundle["shots"]["voice-shot"]
    plan = read_plan(shot)
    assert plan["status"] == "approved"
    assert plan == result["data"]["plan"]
    clip = shot["internal_timeline"]["clips"][0]
    assert (clip["id"], clip["track"], clip["clipType"], clip["status"]) == (
        plan["takes"][0]["clip"], "takes-audio", "audio", "output")
    track = next(row for row in shot["internal_timeline"]["tracks"] if row["id"] == "takes-audio")
    assert (track["kind"], track["status"]) == ("audio", "draft")

"""SM-7a. Placement identity, provider choice and guarded edits on the Plan 126 shot API."""

from __future__ import annotations

import copy
import json

import pytest

from astrid.core.cli.domain_shots import build_parser
from astrid.core.generation import templates
from astrid.sdk import shot_plan
from astrid.sdk.timeline import Timeline
from tests.sdk import test_timeline_restructure as timeline_fixtures

runtime = timeline_fixtures.restructure_runtime

SAME = "sha256:" + "a" * 64
VOICE = "sha256:" + "b" * 64
LEGACY = {"version": 1, "line": "The original line.", "method": ["LM"], "status": "planned",
          "inputs": {"references": [SAME, SAME], "masks": [SAME],
                     "voice": {"media": VOICE, "range": [2, 4]}}}


def unlabel(plan):
    return {**plan, "version": 1,
            "inputs": [{k: v for k, v in row.items() if k != "input_id"} for row in plan["inputs"]]}


def test_migration_distinguishes_identical_placements_and_replays_without_regenerating_ids():
    source = copy.deepcopy(LEGACY)
    listed = shot_plan._converted_plan(source)
    migrated = shot_plan._with_input_ids(listed, seed="retry")
    assert source == LEGACY and migrated["version"] == 2 and unlabel(migrated) == listed
    first, second, mask, voice = migrated["inputs"]
    assert first["media"] == second["media"] == mask["media"] == SAME
    assert voice["use"] == "voice" and voice["range"] == [2, 4]
    assert len({row["input_id"] for row in migrated["inputs"]}) == 4
    assert shot_plan._with_input_ids(listed, seed="retry") == migrated
    assert shot_plan._with_input_ids(migrated, seed="new-request") == migrated
    assert shot_plan._converted_plan(migrated) == migrated
    assert shot_plan._with_input_ids(listed, seed="different-shot") != migrated


def test_reorder_removal_and_source_projection_preserve_metadata_and_old_revision():
    listed = {"version": 1, "steps": [{"name": "block", "note": "Set camera."}],
              "inputs": [{"clip": "guide", "at": -1, "step": "block", "note": "Last frame."},
                         {"media": SAME, "use": "look", "note": "Palette.", "for": "actor"},
                         {"from": {"shot": "previous", "take": "approved"}, "note": "Lighting."},
                         {"make": "A wider plate", "step": "block", "note": "Leave space."}],
              "takes": [{"media": SAME, "step": "block"}]}
    identified = shot_plan._with_input_ids(listed, seed="shot")
    original = copy.deepcopy(identified)
    assert unlabel(identified) == listed
    clip, look, linked, made = identified["inputs"]
    updated = shot_plan.merge_plan(identified, {"inputs": [made, linked, clip]})
    assert updated["inputs"] == [made, linked, clip]
    assert look["input_id"] not in {row["input_id"] for row in updated["inputs"]}
    assert shot_plan._with_input_ids(updated, seed="retry") == updated
    updated["inputs"][1]["from"]["shot"] = "earlier"
    assert identified == original


def test_tag_projection_keeps_the_placement_ids_and_leaves_the_guide_intact():
    rows = [{"use": "character", "for": "actor", "media": SAME, "range": [0, 3], "note": "Camera blockout."},
            {"use": "character", "for": "actor", "media": SAME, "range": [4, 7], "note": "Later range."}]
    plan = shot_plan._with_input_ids({"inputs": rows}, seed="shot")
    original = copy.deepcopy(plan)
    hole = {"name": "refs", "type": "array", "help": "Selected reference placements.",
            "source": {"shot": "inputs[use=character]"},
            "tag_items": {"character": {"id": {"field": "input_id"}, "asset": {"field": "media"},
                                        "range": {"field": "range"}}}}
    recipe = {"template": {"holes": [hole]}, "request": {"media": {"$hole": "refs"}}}
    result = templates.fill(recipe, shot={"shot": plan})
    assert result["media"] == [{"id": row["input_id"], "asset": SAME, "range": row["range"]}
                               for row in plan["inputs"]]
    result["media"][0]["range"][0] = 9
    assert plan == original


def test_refuse_malformed_ids_client_bindings_and_unsupported_or_downgraded_writes():
    row = {"media": SAME, "note": "Reference."}
    current = {"version": 2, "inputs": [{"input_id": "id", **row}]}
    with pytest.raises(shot_plan.ShotPlanError, match="input_id"):
        shot_plan.validate_plan({"version": 1, "inputs": current["inputs"]})
    for invalid in [row, {"input_id": " ", **row}, {"input_id": "two words", **row},
                    {"input_id": None, **row}, {"input_id": "id", **row}]:
        with pytest.raises(shot_plan.ShotPlanError, match="input_id"):
            shot_plan.merge_plan(current, {"inputs": [*current["inputs"], invalid]})
    with pytest.raises(shot_plan.ShotPlanError, match="controls"):
        shot_plan.merge_plan(current, {"controls": [{"digest": "client"}]})
    with pytest.raises(shot_plan.ShotPlanError, match="downgrade"):
        shot_plan.merge_plan(current, {"version": 1, "inputs": [row]})
    for bad in [{**current, "version": 3}, {**current, "controls": []}, current]:
        with pytest.raises(shot_plan.ShotPlanError):
            shot_plan.merge_plan(bad, {"method": ["K"]}, replace=True)


def test_cli_upgrades_legacy_plan_then_repeats_and_reopens_original_revision(
        runtime, tmp_path, capsys, monkeypatch):
    env = runtime
    outbox = tmp_path / "outbox.json"
    timeline = Timeline.open(env.project, "t", client=env.client, outbox_path=outbox)

    def store(t):
        t.bundle["shots"]["film"]["payload"]["metadata"].update({"plan": LEGACY, "other": "untouched"})

    old = timeline.commit(store, label="Historical repeated placements", key="historical")["data"]["accepted_revision_id"]
    parser = build_parser(env.client)
    original_convert = shot_plan.convert_plan
    monkeypatch.setattr(shot_plan, "convert_plan", lambda *a, **k: original_convert(*a, **k, outbox_path=outbox))

    def convert(*flags):
        parsed = parser.parse_args(["plan", "convert", "film", "--project", env.project,
                                    "--timeline", "t", "--json", *flags])
        code = parsed.handler(parsed)
        result = json.loads(capsys.readouterr().out)
        assert code == 0, result
        return result["data"]

    calls = len(env.calls)
    listed = convert()
    assert listed["plan"] == shot_plan._converted_plan(LEGACY)
    assert convert()["unchanged"]
    request = ("--input-ids", "--idempotency-key", "identify-film")
    first = convert(*request)
    assert first["idempotency_key"] == "identify-film"
    assert unlabel(first["plan"]) == listed["plan"]
    assert len({row["input_id"] for row in first["plan"]["inputs"]}) == 4
    for again in [convert(*request), convert("--input-ids"), convert()]:
        assert again["unchanged"] and again["plan"] == first["plan"]
        assert again["revision_id"] == first["revision_id"]
    assert len(env.calls) == calls + 2
    for revision, expected in [(old, LEGACY), (listed["revision_id"], listed["plan"]), (None, first["plan"])]:
        bundle = shot_plan._open(env.client, env.project, "t", revision)
        assert bundle["shots"]["film"]["payload"]["metadata"] == {"plan": expected, "other": "untouched"}


@pytest.fixture
def public_inventory(tmp_path, monkeypatch):
    """The actual PK-5 shared fixture declares two providers and refuses any invocation of their code."""
    from astrid.core.extensions import registry
    from astrid.sdk import reference_edits
    from tests.core.pack.test_public_capabilities import _world

    monkeypatch.setattr(registry, "disabled_ids", lambda: frozenset())
    world = _world(tmp_path / "authority")
    inventory = {name: getattr(world, name) for name in ("registry", "group", "entries", "index")}
    monkeypatch.setattr(reference_edits, "_inventory", lambda: inventory)
    yield inventory
    assert not (world.logs / "ramp.log").exists()
    assert not (world.logs / "alternate.log").exists()


def test_runtime_reference_cli_uses_real_media_and_commits_once_per_gesture(
        runtime, public_inventory, tmp_path, monkeypatch, capsys):
    from astrid.sdk import reference_edits
    from astrid.sdk.remote import RemoteMedia

    env = runtime
    def list_project_objects(project, **kwargs):
        page = env.service.list_project_objects(project, **kwargs)
        return page["items"], page["next_cursor"]

    env.generated.list_project_objects = list_project_objects
    env.client.media = RemoteMedia(env.client._remote._transport)
    image = next(row["digest"] for row in env.service.list_project_objects(env.project)["items"]
                 if row["media_type"] == "image/png")
    image = "sha256:" + image.removeprefix("sha256:")
    assert env.client.media.show(env.project, image).ok
    outbox = tmp_path / "outbox.json"
    timeline = Timeline.open(env.project, "t", client=env.client, outbox_path=outbox)
    same = {"media": image, "use": "look", "note": "The same image."}
    initial = {"version": 2, "inputs": [{"input_id": "actor", **same}, {"input_id": "street", **same}]}

    def seed(t):
        t.bundle["shots"]["film"]["payload"]["metadata"]["plan"] = initial

    base = timeline.commit(seed, label="Shared placements", key="base")["data"]["accepted_revision_id"]
    baseline_calls = len(env.calls)
    edit = reference_edits.edit_reference
    monkeypatch.setattr(reference_edits, "edit_reference",
                        lambda *a, **k: edit(*a, **k, outbox_path=outbox))
    parser = build_parser(env.client)

    def cli(*flags, success=True):
        parsed = parser.parse_args(["plan", "reference", "occ-film", "--project", env.project,
                                    "--timeline", "t", "--json", "--input-id", "street",
                                    "--component", "image", *flags])
        code = parsed.handler(parsed)
        result = json.loads(capsys.readouterr().out)
        assert code == (0 if success else 1), result
        return result["data"] if success else result["error"]

    offer = cli()
    assert offer["status"] == "choose", offer
    assert offer["query"]["expected_revision"] == base
    assert {row["provider"] for row in offer["choices"]} == {"ramp.ramp", "alternate.alternate"}
    provider = next(row for row in offer["choices"] if row["provider"] == "ramp.ramp")
    controls = ["--value", "0.65", "--expected-revision", base, "--idempotency-key", "edit-9",
                "--selection-revision", offer["selection_revision"]]
    assert cli(*controls, success=False)["code"] == "validation_error"
    assert len(env.calls) == baseline_calls
    command = [*controls, "--provider", provider["provider"]]
    first = cli(*command)
    binding = first["controls"][0]["binding"]
    assert binding["provider"] == provider["provider"] and binding["digest"] == provider["digest"]
    assert first["controls"][0]["values"] == [{"input_id": "street", "component": "image", "value": .65}]
    assert cli(*command) == first
    stale = [*command]
    stale[1] = "0.4"
    assert cli(*stale, success=False)["code"] == "conflict"
    # The outbox confirms an acknowledged function with its original body and key.
    # This is one accepted revision even though the same request crossed the wire twice.
    assert len(env.calls) == baseline_calls + 2
    assert env.calls[-2] == env.calls[-1] and env.replies[-2] == env.replies[-1]
    assert env.replies[-1]["data"]["accepted_revision_id"] == first["revision"]
    assert cli()["choices"][0]["provider"] == binding["provider"]
    request = {"media": [{"id": row["input_id"], "asset": image, "modality": "image",
                           "role": "reference"} for row in initial["inputs"]]}
    projected = reference_edits.project_controls(env.client, env.project, "t", "occ-film", first["revision"], request)
    assert projected == {**request, "controls": first["controls"]} and "controls" not in request
    from astrid.sdk.workspace_client import WorkspaceClientError

    lost_ack = WorkspaceClientError(0, "unavailable", "lost ACK")

    def lose_ack(*args, **kwargs):
        env.send(*args, **kwargs)
        raise lost_ack

    reset_command = ["--reset", "--expected-revision", first["revision"], "--idempotency-key", "reset-9"]
    env.generated.commit_timeline = lose_ack
    assert cli(*reset_command, success=False)["code"] == "outcome_unknown"
    env.generated.commit_timeline = env.send
    reset = cli(*reset_command)
    assert reset["controls"] == [] and len(env.calls) == baseline_calls + 4
    assert env.calls[-2] == env.calls[-1] and env.replies[-2] == env.replies[-1]
    assert reset["revision"] != first["revision"] and reset["revision"] == env.replies[-1]["data"]["accepted_revision_id"]
    assert len({r["data"]["accepted_revision_id"] for r in env.replies[baseline_calls:]}) == 2
    for revision, expected in [(base, initial), (first["revision"], {**initial, "controls": first["controls"]}),
                               (reset["revision"], initial)]:
        bundle = shot_plan._open(env.client, env.project, "t", revision)
        assert shot_plan.read_plan(bundle["shots"]["film"]) == expected
    # Undo restores the prior intent as a new guarded edit. Every earlier
    # accepted snapshot stays immutable and addressable.
    offer = cli()
    assert offer["query"]["expected_revision"] == reset["revision"]
    undone = cli("--value", "0.65", "--expected-revision", reset["revision"], "--idempotency-key", "undo-9",
                 "--selection-revision", offer["selection_revision"], "--provider", binding["provider"])
    assert undone["controls"] == first["controls"]
    assert undone["revision"] == first["revision"]
    head = shot_plan._open(env.client, env.project, "t")
    assert shot_plan.read_plan(head["shots"]["film"]) == {**initial, "controls": first["controls"]}
    reset_snapshot = shot_plan._open(env.client, env.project, "t", reset["revision"])
    assert shot_plan.read_plan(reset_snapshot["shots"]["film"]) == initial


@pytest.fixture
def shared_shot(public_inventory):
    from types import SimpleNamespace

    from astrid.sdk import reference_edits
    from astrid.sdk.contracts import DomainResult

    block = "sha256:" + "f" * 64
    details = {SAME: {"digest": SAME, "media_type": "image/png"},
               block: {"digest": block, "media_type": "video/mp4", "has_audio": True},
               VOICE: {"digest": VOICE, "media_type": "audio/wav"}}
    plan = {"version": 2, "inputs": [
        {"input_id": "actor", "media": SAME, "note": "Portrait."},
        {"input_id": "street", "media": SAME, "note": "The same image again."},
        {"input_id": "motion", "media": block, "use": "motion", "note": "Blockout."},
        {"input_id": "voice", "media": VOICE, "use": "voice", "range": [2, 4], "note": "Performance."},
        {"input_id": "clip", "clip": "linked", "note": "Unresolved clip."},
    ]}
    bundle = {"base_parent": {"revision_id": "r12"}, "placements": [{"occurrence_id": "shot-7", "shot_id": "s1"}],
              "shots": {"s1": {"payload": {"metadata": {"plan": plan}}}}}
    client = SimpleNamespace(
        media=SimpleNamespace(show=lambda p, ref: DomainResult.success(details.get(ref))),
        timelines=SimpleNamespace(open_bundle=lambda *a, **k: DomainResult.success({"bundle": bundle})))

    def preview(identifier="street", component="image", **kwargs):
        return reference_edits.preview_reference(client, "project", "t", "shot-7", identifier, component, **kwargs)

    def edit(answer, provider="ramp.ramp", value=.3):
        return {**{k: v for k, v in answer.data["query"].items() if k not in ("entry", "host")},
                "provider": provider, "value": value, "request_id": "change",
                "selection_revision": answer.data["selection_revision"]}

    def apply(request, *, reset=False, as_reference=False, replace_provider=False):
        query = reference_edits._validate_edit(request, reset)
        updated = reference_edits._updated(client, "project", plan, request, query,
                                          reset=reset, as_reference=as_reference, replace_provider=replace_provider)
        plan.clear()
        plan.update(updated)
        return copy.deepcopy(plan)

    def project(media, **kwargs):
        return reference_edits.project_controls(client, "project", "t", "shot-7", "r12", {"media": media, **kwargs})

    return SimpleNamespace(plan=plan, bundle=bundle, details=details, client=client, preview=preview, edit=edit,
                           apply=apply, project=project, block=block, inventory=public_inventory)


def test_refuse_ambiguous_stale_forged_and_unavailable_bindings(shared_shot, monkeypatch):
    from dataclasses import replace

    from astrid.core.extensions import registry
    from astrid.sdk import reference_edits

    shot = shared_shot
    original = copy.deepcopy(shot.plan)
    assert not shot.preview("clip").ok
    assert not shot.preview("missing").ok
    assert not shot.preview("street", "audio").ok
    assert shot.preview(expected_revision="old").error.code == "conflict"
    request = shot.edit(shot.preview())
    for bad in [{"digest": "forged"}, {"port": "Picture 2"}, {"provider": ""}, {"provider": "missing"},
                {"value": True}, {"value": {"signal": 0.5}}, {"value": "0.65"}, {"value": None},
                {"value": 2}, {"value": -1}, {"value": float("nan")},
                {"selection_revision": "stale"}, {"version": True}, {"component": "other"}]:
        with pytest.raises(shot_plan.ShotPlanError):
            shot.apply({**request, **bad})
    old_group = shot.inventory["group"]
    shot.inventory["group"] = replace(old_group, revision=old_group.revision + 1)
    with pytest.raises(shot_plan.ShotPlanError, match="selection changed"):
        shot.apply(request)
    shot.inventory["group"] = old_group
    assert shot.plan == original
    saved = shot.apply(request)
    monkeypatch.setattr(registry, "disabled_ids", lambda: frozenset({"ramp.ramp"}))
    shot.inventory["registry"].load()
    preview = shot.preview()
    assert preview.data["saved"] == saved["controls"][0]
    assert [row["provider"] for row in preview.data["choices"]] == ["alternate.alternate"]
    with pytest.raises(shot_plan.ShotPlanError):
        shot.apply(shot.edit(preview, "alternate.alternate"))
    with pytest.raises(shot_plan.ShotPlanError):
        shot.project([{"id": "street", "asset": SAME, "role": "reference", "modality": "image"}])
    assert shot.plan == saved
    monkeypatch.setattr(reference_edits, "_inventory", lambda: pytest.fail("reset cannot need a provider"))
    reset = {k: v for k, v in request.items() if k not in ("value", "provider", "selection_revision")}
    assert shot.apply(reset, reset=True) == original


def test_replacement_is_explicit_and_carries_all_eligible_rows_without_mutating_the_guide(shared_shot):
    shot = shared_shot
    guide = copy.deepcopy(shot.plan["inputs"][2])
    shot.apply(shot.edit(shot.preview(), value=.65))
    assert not shot.preview("motion", "video").ok
    video = shot.edit(shot.preview("motion", "video", as_reference=True))
    with pytest.raises(shot_plan.ShotPlanError, match="guide"):
        shot.apply(video)
    saved = shot.apply(video, as_reference=True)
    assert saved["inputs"][2] == guide
    assert len(shot.preview().data["saved"]["values"]) == 2
    new_choice = shot.edit(shot.preview(), provider="alternate.alternate", value=.4)
    with pytest.raises(shot_plan.ShotPlanError, match="explicitly replace"):
        shot.apply(new_choice)
    changed = shot.apply(new_choice, replace_provider=True)
    control, = changed["controls"]
    assert control["binding"]["provider"] == "alternate.alternate"
    assert {(v["input_id"], v["component"], v["value"]) for v in control["values"]} == {
        ("street", "image", .4), ("motion", "video", .3)}
    media = [{"id": "street", "asset": SAME, "role": "reference", "modality": "image"},
             {"id": "motion", "asset": shot.block, "role": "reference", "modality": "video"}]
    assert shot.project(media)["controls"] == changed["controls"]
    for invalid in [media[:1], [*media, media[0]], [media[0], {**media[1], "role": "guide"}],
                    [media[0], {**media[1], "asset": SAME}]]:
        with pytest.raises(shot_plan.ShotPlanError):
            shot.project(invalid)
    with pytest.raises(shot_plan.ShotPlanError, match="override"):
        shot.project(media, controls=[])
    assert shot.plan["inputs"][2] == guide
    reordered = shot_plan.merge_plan(changed, {"inputs": list(reversed(changed["inputs"]))})
    assert reordered["controls"] == changed["controls"]
    assert shot_plan.merge_plan(changed, {"line": "An edit."})["controls"] == changed["controls"]
    with pytest.raises(shot_plan.ShotPlanError, match="reset"):
        shot_plan.merge_plan(changed, {"inputs": changed["inputs"][2:]})
    with pytest.raises(shot_plan.ShotPlanError, match="controls"):
        shot_plan.merge_plan(changed, {"controls": changed["controls"]})
    shot.bundle["base_parent"]["revision_id"] = "r13"
    with pytest.raises(shot_plan.ShotPlanError, match="changed"):
        shot.project(media)


def test_audio_must_match_verified_video_source_and_host_capability(shared_shot, tmp_path):
    import hashlib
    import subprocess

    from astrid.sdk import reference_edits
    from astrid.sdk.contracts import DomainResult

    shot = shared_shot
    video = tmp_path / "with-audio.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:r=8:d=1",
                    "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "1",
                    "-pix_fmt", "yuv420p", str(video)], check=True)
    digest = "sha256:" + hashlib.sha256(video.read_bytes()).hexdigest()
    shot.details[digest] = {"digest": digest, "media_type": "video/mp4"}
    shot.plan["inputs"][2]["media"] = digest
    source = {"content_identity": digest, "local_path": str(video)}
    shot.client.media.open = lambda *a, **k: DomainResult.success(source)
    assert reference_edits._has_soundtrack(shot.client, "project", digest)
    assert not reference_edits._has_soundtrack(shot.client, "project", SAME)
    # This particular PK-5 host hook offers images and video only. A declared
    # soundtrack in the schema does not overrule its current refusal.
    preview = shot.preview("motion", "soundtrack", as_reference=True)
    assert preview.ok and preview.data["choices"] == []
    with pytest.raises(shot_plan.ShotPlanError):
        shot.apply(shot.edit(preview), as_reference=True)
    assert not shot.preview("voice", "soundtrack").ok
    assert "controls" not in shot.plan


def test_neutral_deletes_the_binding_and_restores_the_original_guide(shared_shot):
    shot = shared_shot
    original = copy.deepcopy(shot.plan)
    shot.apply(shot.edit(shot.preview(), value=0))
    assert shot.plan["controls"][0]["values"][0]["value"] == 0
    assert shot.apply(shot.edit(shot.preview(), value=1)) == original
    assert shot.project([]) == {"media": []}


def test_cannot_swap_providers_if_a_previous_component_would_be_lost(shared_shot, monkeypatch):
    from dataclasses import replace

    shot = shared_shot
    shot.apply(shot.edit(shot.preview(), value=.5))
    shot.apply(shot.edit(shot.preview("motion", "video", as_reference=True)), as_reference=True)
    saved = copy.deepcopy(shot.plan)
    registry = shot.inventory["registry"]
    admitted = registry.contributions

    def restrict(*args, **kwargs):
        rows = admitted(*args, **kwargs)
        return [replace(row, fields={**row.fields, "operations": [
            {"operation": "reference.strength", "version": 1, "components": ["image"]}]})
                if row.id == "alternate.alternate" else row for row in rows]

    monkeypatch.setattr(registry, "contributions", restrict)
    choice = shot.edit(shot.preview(), provider="alternate.alternate")
    with pytest.raises(shot_plan.ShotPlanError, match="compatible"):
        shot.apply(choice, replace_provider=True)
    assert shot.plan == saved


def test_ambiguous_occurrence_and_tampered_stored_values_fail_closed(shared_shot):
    shot = shared_shot
    saved = shot.apply(shot.edit(shot.preview()))
    binding = saved["controls"][0]
    values = binding["values"]
    for damaged in [{**binding, "values": values + values},
                    {**binding, "values": [{**values[0], "input_id": "absent"}]},
                    {**binding, "values": [{**values[0], "value": True}]},
                    {**binding, "binding": {**binding["binding"], "digest": ""}}]:
        with pytest.raises(shot_plan.ShotPlanError):
            shot_plan.validate_plan({**saved, "controls": [damaged]}, stored=True)
    shot.bundle["placements"].append({"occurrence_id": "other", "shot_id": "s1"})
    assert not shot.preview().ok
    shot.bundle["placements"][-1]["occurrence_id"] = "shot-7"
    assert not shot.preview().ok


def test_public_cli_projects_a_bound_tag_into_a_local_request_only(shared_shot, tmp_path, monkeypatch):
    from contextlib import nullcontext

    from astrid.core.generation import cli

    shot = shared_shot
    shot.plan["inputs"][1]["use"] = "look"
    saved = shot.apply(shot.edit(shot.preview()))
    # Keep the actual external recipes with SM-7b. This test exercises the
    # Agent's generic tag selector and request-writing path end to end.
    hole = {"name": "references", "source": {"shot": "inputs[use=look]"}, "type": "array",
            "help": "The placed look.", "tag_items": {"look": {
                "asset": {"field": "media"}, "id": {"field": "input_id"},
                "modality": "image", "role": "reference"}}}
    recipe = {"template": {"holes": [hole]}, "request": {"media": {"$hole": "references"}}}
    monkeypatch.setattr(cli, "_open_client", lambda: nullcontext(shot.client))
    monkeypatch.setattr(templates, "find", lambda _: recipe)
    path = tmp_path / "request.json"
    assert cli.main(["video", "--entry", "h3", "--template", "references", "--from-shot", "shot-7",
                     "--project", "p", "--timeline", "t", "--write", str(path)]) == 0
    assert json.loads(path.read_text()) == {
        "media": [{"id": "street", "asset": SAME, "role": "reference", "modality": "image"}],
        "controls": saved["controls"]}
    assert "controls" not in recipe["request"]


def test_a_shadowed_pack_cannot_borrow_the_managed_provider_identity(shared_shot, tmp_path):
    from dataclasses import replace

    shot = shared_shot
    group = shot.inventory["group"]
    shot.inventory["group"] = replace(group, paths={**group.paths, "ramp": tmp_path / "other"})
    preview = shot.preview()
    assert [row["provider"] for row in preview.data["choices"]] == ["alternate.alternate"]
    with pytest.raises(shot_plan.ShotPlanError):
        shot.apply(shot.edit(preview, provider="ramp.ramp"))
    assert "controls" not in shot.plan

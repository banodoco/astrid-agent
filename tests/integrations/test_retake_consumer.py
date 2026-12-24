"""RT-2 - the public Retake caller.

One project checklist, two shot plans and two inputs, driven through the public
``astrid generate`` and ``astrid timelines shots plan`` commands against a
recorded CPU worker. Nothing here reaches a Runtime, a machine or H3: the worker
keeps the exact request the public caller sent and the fake client answers the
reads the flow needs, so the parity the commands promise is asserted on the
bytes that cross the public boundary.

Plan 126's shot-plan data and the fixtures its own tests pin are untouched; this
file carries its own fixture (a checklist, an approved take and two inputs).
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.cli import domain_shots, domain_tasks
from astrid.core.generation import cli as generation_cli
from astrid.sdk import shot_plan
from astrid.sdk.contracts import DomainResult

# The H3 generator is the installed ``steerable_motion`` pack, never an in-repo module.
pytestmark = pytest.mark.usefixtures("steerable_motion_host")

CHECKLIST_KIND = "h3_av.recast-checklist"
SOURCE = "sha256:" + "a1" * 32
VOICE = "sha256:" + "b2" * 32
MASK = "sha256:" + "c3" * 32
APPROVED_TAKE = "sha256:" + "d4" * 32
PROJECT = "proj-126"
TIMELINE = "scene-12"
LINE = "You have two options."


def _shot(name, plan, media):
    """One timeline shot: a plan beside one placed picture clip."""
    return {
        "payload": {"name": name, "metadata": {"plan": plan}},
        "internal_timeline": {
            "tracks": [{"id": "plate", "kind": "visual"}],
            "clips": [{"id": f"{name}-clip", "clipType": "media", "track": "plate",
                       "asset": "plate", "at": 0, "from": 0, "to": 10}],
            "registry": {"assets": {"plate": {"media_id": media}}},
        },
    }


@pytest.fixture
def retake_126():
    """The 126 fixture: an existing checklist, an approved take and two inputs."""
    shots = {
        "shot-closeup": _shot("12A close-up", {
            "version": 1,
            "on_screen": ["Morpheus"],
            "line": LINE,
            "intent": "re-say the line on the real performance",
            "method": ["LM"],
            "check": "mouth follows the voice track",
            "inputs": {"references": [SOURCE], "masks": [MASK],
                       "voice": {"media": VOICE, "range": [5.0, 8.0]}},
            "status": "take_ready",
            "takes": [{"generation": "run-approved", "media": APPROVED_TAKE,
                       "covers": ["LM"], "note": "take the owner approved"}],
        }, SOURCE),
        "shot-wide": _shot("12B wide", {
            "version": 1,
            "on_screen": ["Morpheus"],
            "line": "Two options.",
            "method": ["V"],
            "status": "planned",
            "inputs": {"voice": {"media": VOICE, "range": [8.0, 9.5]}},
        }, SOURCE),
    }
    placements = [
        {"occurrence_id": "occ-closeup", "shot_id": "shot-closeup",
         "placement": {"start_ms": 0}, "duration_ms": 3000, "source_offset": 0},
        {"occurrence_id": "occ-wide", "shot_id": "shot-wide",
         "placement": {"start_ms": 3000}, "duration_ms": 1500, "source_offset": 0},
    ]
    return {
        "checklist": {"document_id": "doc-126-checklist", "kind": CHECKLIST_KIND,
                      "title": "Scene 12 - Retake", "revision_id": "rev-0"},
        "inputs": {"source": SOURCE, "voice": VOICE, "mask": MASK},
        "shots": shots,
        "placements": placements,
        "bundle": {"shots": shots, "placements": placements,
                   "base_parent": {"revision_id": "rev-0"}},
    }


def _read_request(path):
    return None if path is None else json.loads(Path(path).read_text(encoding="utf-8"))


class RecordedWorker:
    """The recorded CPU worker: it answers the public caller and keeps every request."""

    def __init__(self, bundle):
        self.bundle = bundle
        self.requests = []
        self.jobs = []
        self.cancels = []
        self.refusal = None

    # -- the generation facade the CLI calls ---------------------------------
    def video(self, **kwargs):
        self.requests.append(_read_request(kwargs.get("request")))
        if self.refusal is not None:
            raise self.refusal
        if kwargs.get("dry_run"):
            # A dry run plans the request and admits nothing.
            return SimpleNamespace(ok=True, kernel_task_id=None, to_dict=lambda: {"dry_run": True})
        task = f"task-{len(self.jobs) + 1:04d}"
        self.jobs.append(task)
        if kwargs.get("recovery_path"):
            Path(kwargs["recovery_path"]).write_text(
                json.dumps({"task_id": task, "placement": kwargs.get("placement")}), encoding="utf-8")
        return SimpleNamespace(ok=True, kernel_task_id=task,
                               to_dict=lambda: {"kernel_task_id": task, "project_id": None})

    # -- the Runtime client the CLI opens ------------------------------------
    def client(self):
        return _FakeClient(self)


class _FakeClient:
    """The two Runtime reads the flow needs: the timeline bundle and task state."""

    def __init__(self, worker):
        self.worker = worker
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @property
    def timelines(self):
        def open_bundle(project, timeline, **kwargs):
            self.calls.append(("open_bundle", project, timeline))
            return SimpleNamespace(ok=True, data={"bundle": self.worker.bundle})
        return SimpleNamespace(open_bundle=open_bundle)

    @property
    def tasks(self):
        worker = self.worker

        def show(task_id):
            self.calls.append(("tasks.show", task_id))
            return DomainResult.success({"task_id": task_id, "state": "running"})

        def cancel(task_id, idempotency_key=None):
            self.calls.append(("tasks.cancel", task_id))
            worker.cancels.append(task_id)
            return DomainResult.success({"task_id": task_id, "state": "cancelled"})

        def list_(project, limit=None, **kwargs):
            self.calls.append(("tasks.list", project))
            return DomainResult.success([[{"id": task} for task in worker.jobs], None])

        return SimpleNamespace(show=show, cancel=cancel, list=list_)


def _install_worker(monkeypatch, bundle, refusal=None):
    worker = RecordedWorker(bundle)
    worker.refusal = refusal
    monkeypatch.setattr(generation_cli, "_generate_facade", lambda: worker)
    monkeypatch.setattr(generation_cli, "_open_client", worker.client)
    return worker


def _install_plan_store(monkeypatch, bundle, *, stale=False):
    """Let the real ``shot_plan.set_plan`` run against a recording timeline."""
    store = SimpleNamespace(bundle=bundle, commits=[], stale=stale)

    class FakeTimeline:
        def __init__(self):
            # A stale edit commits onto a head that no longer carries the shot.
            self.bundle = {} if store.stale else store.bundle

        @classmethod
        def open(cls, project, timeline, *, client=None, outbox_path=None):
            return cls()

        def commit(self, edit, *, label, key):
            edit(self)
            store.commits.append({"label": label, "key": key})
            return {"data": {"accepted_revision_id": f"rev-{len(store.commits)}"}}

    monkeypatch.setattr("astrid.sdk.timeline.Timeline", FakeTimeline)
    return store


def _run_shots(client, argv):
    parsed = domain_shots.build_parser(client).parse_args(argv)
    return parsed.handler(parsed)


def _run_tasks(client, argv):
    parsed = domain_tasks.build_parser(client).parse_args(argv)
    return parsed.handler(parsed)


def _redub_args(occurrence):
    """The public retake recipe for one occurrence, with its three set holes."""
    return [
        "video", "--entry", "h3", "--template", "h3:shot-fixed-audio-redub",
        "--from-shot", occurrence, "--project", PROJECT, "--timeline", TIMELINE,
        "--set", "duration=3", "--set", "during=[0,3]", "--set", "mask=" + json.dumps(MASK),
    ]


# -- the public template command ---------------------------------------------

def test_template_command_shows_the_recipe_holes(capsys):
    assert generation_cli.main(["templates", "list"]) == 0
    assert "h3:shot-fixed-audio-redub" in capsys.readouterr().out

    assert generation_cli.main(["templates", "show", "h3:shot-fixed-audio-redub"]) == 0
    shown = json.loads(capsys.readouterr().out)
    holes = {hole["name"]: hole["source"] for hole in shown["template"]["holes"]}
    assert holes["prompt"] == {"shot": "line"}
    assert holes["voice"] == {"shot": "inputs.voice.media"}
    assert holes["voice_range"] == {"shot": "inputs.voice.range"}
    assert holes["source"] == {"occurrence": "media"}


# -- direct request, template dry run, submit, job, cancel and receipt --------

def test_template_request_matches_the_direct_request(monkeypatch, tmp_path, capsys):
    worker = _install_worker(monkeypatch, {})
    written = tmp_path / "request.json"
    stock = ["video", "--entry", "h3", "--template", "h3:source-free",
             "--set", "duration=3", "--set", "prompt=" + json.dumps(LINE)]

    # The template command writes the request the direct command consumes.
    assert generation_cli.main([*stock, "--write", str(written)]) == 0
    capsys.readouterr()
    assert worker.requests == []

    assert generation_cli.main(["video", "--entry", "h3", "--input", f"request={written}",
                                "--dry-run", "--json"]) == 0
    capsys.readouterr()
    assert generation_cli.main([*stock, "--dry-run", "--json"]) == 0
    capsys.readouterr()

    assert worker.requests[0] == worker.requests[1]
    assert worker.requests[0] == json.loads(written.read_text(encoding="utf-8"))
    assert worker.jobs == []


def test_from_shot_template_carries_the_plan_line_and_voice_slice(retake_126, monkeypatch, capsys):
    worker = _install_worker(monkeypatch, retake_126["bundle"])

    assert generation_cli.main([*_redub_args("occ-closeup"), "--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["template_source"]["shot"] == "shot-closeup"
    assert payload["template_source"]["resolved_asset"] == SOURCE
    assert worker.jobs == []

    request = worker.requests[0]
    assert request["prompt"] == LINE
    placed = request["media"][0]
    assert placed["asset"] == SOURCE and placed["range"] == [0.0, 3.0]
    voice = request["media"][1]
    assert voice["id"] == "voice" and voice["asset"] == VOICE and voice["range"] == [5.0, 8.0]


def test_submit_job_cancel_and_receipt_agree(retake_126, monkeypatch, tmp_path, capsys):
    worker = _install_worker(monkeypatch, retake_126["bundle"])
    client = worker.client()
    receipt = tmp_path / "receipt.json"

    submitted = generation_cli.main([
        "video", "--entry", "h3", "--template", "h3:source-free",
        "--set", "duration=3", "--set", "prompt=" + json.dumps(LINE),
        "--project", PROJECT, "--no-wait", "--recovery-path", str(receipt), "--json"])
    assert submitted == 0
    payload = json.loads(capsys.readouterr().out)
    task_id = payload["kernel_task_id"]
    assert task_id == worker.jobs[0]
    assert payload["open_url"].endswith(PROJECT)

    # The admission receipt names the same task the CLI reported.
    assert json.loads(receipt.read_text(encoding="utf-8"))["task_id"] == task_id

    assert _run_tasks(client, ["show", task_id, "--project", PROJECT, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["task_id"] == task_id

    assert _run_tasks(client, ["cancel", task_id, "--project", PROJECT, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["state"] == "cancelled"
    assert worker.cancels == [task_id]


# -- takes and approval on the 126 fixture -----------------------------------

def test_add_take_and_approve_take_on_two_clips(retake_126, monkeypatch, capsys):
    store = _install_plan_store(monkeypatch, retake_126["bundle"])
    client = RecordedWorker(retake_126["bundle"]).client()

    # The picture shot: a new take covering LM, then the owner's approval.
    assert _run_shots(client, [
        "plan", "set", "shot-closeup", "--project", PROJECT, "--timeline", TIMELINE,
        "--add-take", json.dumps({"generation": "run-2", "media": SOURCE, "covers": ["LM"]}),
        "--set", "status=approved", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    # The voice-only shot: a take with no generation at all, then approval.
    assert _run_shots(client, [
        "plan", "set", "shot-wide", "--project", PROJECT, "--timeline", TIMELINE,
        "--add-take", json.dumps({"media": VOICE, "covers": ["V"], "note": "voice slice"}),
        "--set", "status=approved", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    closeup = shot_plan.read_plan(retake_126["bundle"]["shots"]["shot-closeup"])
    wide = shot_plan.read_plan(retake_126["bundle"]["shots"]["shot-wide"])
    assert closeup["status"] == "approved"
    assert [take["generation"] for take in closeup["takes"]] == ["run-approved", "run-2"]
    assert wide["status"] == "approved"
    assert wide["takes"] == [{"media": VOICE, "covers": ["V"], "note": "voice slice"}]
    assert len(store.commits) == 2


def test_keep_shot_skips_generation_and_approval(retake_126, monkeypatch, capsys):
    store = _install_plan_store(monkeypatch, retake_126["bundle"])
    worker = _install_worker(monkeypatch, retake_126["bundle"])

    assert _run_shots(worker.client(), [
        "plan", "set", "shot-wide", "--project", PROJECT, "--timeline", TIMELINE,
        "--replace", "--set", "method=K", "--set", "status=approved", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    plan = shot_plan.read_plan(retake_126["bundle"]["shots"]["shot-wide"])
    assert plan["status"] == "approved" and "takes" not in plan
    assert worker.requests == [] and worker.jobs == []
    assert len(store.commits) == 1


def test_voice_only_approval_needs_no_picture_generation(retake_126, monkeypatch, capsys):
    _install_plan_store(monkeypatch, retake_126["bundle"])
    worker = _install_worker(monkeypatch, retake_126["bundle"])

    assert _run_shots(worker.client(), [
        "plan", "set", "shot-wide", "--project", PROJECT, "--timeline", TIMELINE,
        "--add-take", json.dumps({"media": VOICE, "covers": ["V"]}),
        "--set", "status=approved", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert worker.requests == [] and worker.jobs == []


# -- refusals create no job ---------------------------------------------------

def test_denied_execution_creates_no_job(retake_126, monkeypatch, capsys):
    from astrid.sdk.exceptions import CapabilityValidationError

    worker = _install_worker(monkeypatch, retake_126["bundle"],
                             refusal=CapabilityValidationError("execution denied by policy"))

    assert generation_cli.main([*_redub_args("occ-closeup"), "--no-wait", "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "blocked"
    assert worker.jobs == []


def test_missing_h3_creates_no_job(retake_126, monkeypatch, capsys):
    from astrid.core.generation import entries

    worker = _install_worker(monkeypatch, retake_126["bundle"])

    def _missing(entry_id, inputs, **kwargs):
        raise ValueError(f"entry {entry_id!r} is not installed")

    monkeypatch.setattr(entries, "resolve_entry_inputs", _missing)

    assert generation_cli.main([*_redub_args("occ-closeup"), "--no-wait", "--json"]) == 2
    assert "not installed" in capsys.readouterr().out
    assert worker.jobs == []


def test_stale_edit_creates_no_job(retake_126, monkeypatch, capsys):
    worker = _install_worker(monkeypatch, retake_126["bundle"])
    _install_plan_store(monkeypatch, retake_126["bundle"], stale=True)

    assert _run_shots(worker.client(), [
        "plan", "set", "shot-closeup", "--project", PROJECT, "--timeline", TIMELINE,
        "--set", "status=approved", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "conflict"
    assert worker.jobs == []


# -- stock requests -----------------------------------------------------------

def test_stock_request_needs_no_strength_provider(monkeypatch, tmp_path, capsys):
    worker = _install_worker(monkeypatch, {})

    # The stock recipe admits with no strength value at all.
    assert generation_cli.main([
        "video", "--entry", "h3", "--template", "h3:source-free",
        "--set", "duration=3", "--set", "prompt=" + json.dumps(LINE),
        "--project", PROJECT, "--no-wait", "--json"]) == 0
    capsys.readouterr()
    assert worker.jobs == ["task-0001"]
    assert worker.requests[0]["media"] == []

    # A request that carries one is refused before any job exists.
    carrying = tmp_path / "strength.json"
    carrying.write_text(json.dumps({**worker.requests[0], "strength": 0.5}), encoding="utf-8")
    assert generation_cli.main(["video", "--entry", "h3", "--input", f"request={carrying}",
                                "--dry-run", "--json"]) == 2
    assert "strength" in capsys.readouterr().out
    assert worker.jobs == ["task-0001"]

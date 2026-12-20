"""WS-3d: ``generate requirements --apply`` is a thin layer over RS1.5's runner.

One coordinator (``OperationRunner``), one ``ApplyRefused`` and one boundary
B label, each proven here. The apply command runs end to end through the
owner-enrolled custody home with the WS-3 writers bound as RS1.5
``ActionWriter`` adapters: the real fetch-models writer (HTTP is an
``httpx.MockTransport``, no socket) and the managed node installer seam (a
local Git clone stands in for ``restore_pack``). The public producer, digest,
entry publisher and custody files are the real ones. The Runtime handshake is
a fixed ``AuthenticatedContext``; ``ASTRID_HOME`` is the per-test sandbox.
Model cases run on every hosted runner (boundary B); the node checkout case is
on the declared POSIX lane, as RS1.5's is.
"""
from __future__ import annotations

import ast
import contextlib
import copy
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from astrid.core.generation import requirements
from astrid.core.generation import requirements_admission as admission
from astrid.core.generation import requirements_apply as ws3
from astrid.core.generation import requirements_apply_io as apply_io
from astrid.core.generation import requirements_enrollment as enrollment
from astrid.core.generation import requirements_resume as resume
from astrid.core.generation.requirements_admission import (
    AuthenticatedContext,
    IssuerIdentity,
    current_issuer,
    entry_selection,
)
from astrid.core.generation.requirements_record import RecordRefused
from tests.core.generation.test_rs15_resume_contract import (
    PAYLOADS,
    REPO,
    _git,
    _models,
    _upstream,
    _workflow,
)

ASTRID = Path(apply_io.__file__).resolve().parents[2]
CONTEXT = AuthenticatedContext("realm-ws3d", "actor-ws3d", "session-1")
NODE_CHECKOUT = pytest.mark.posix_native


class FakeManaged:
    """The attributes ``ExactActionWriters`` reads from ``ManagedAssetTarget``."""

    def __init__(self, target, log):
        self.root, self.python = Path(target["root"]), target["python"]
        self.models_root = Path(target["models_root"])
        self.custom_nodes_root = Path(target["custom_nodes_root"])
        self.log = log

    @contextlib.contextmanager
    def install_lock(self, *, deadline):
        self.log.append("lock")
        yield


def _case(tmp_path, monkeypatch, *, with_node=False, in_pack_model=False):
    import vibecomfy.requirements as producer
    from vibecomfy.entries import import_as_entry
    from vibecomfy.node_packs import _install

    root = tmp_path.resolve()
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(root / "entries"))
    monkeypatch.setattr(_install, "get_known_node_packs", lambda **kwargs: [])
    monkeypatch.setattr(_install, "resolve_node_packs", lambda *args, **kwargs: [])
    upstream, commit, tree = _upstream(root)
    managed = root / "managed"
    comfy = managed / "ComfyUI"
    for directory in (comfy / "models", comfy / "custom_nodes"):
        directory.mkdir(parents=True)
    python = managed / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"#!fixture interpreter bytes\n")
    python.chmod(0o755)
    # Download-only plans use the real WS-3c measurement: the selected target
    # reports required_disk_bytes None, exactly as selected_target() does, and
    # the preview's producer binds the measured need into the plan. Node plans
    # keep a fixed fixture value (WS-3c cannot measure a node install yet).
    measured = not with_node
    target = {"placement_class": "local", "location": "local", "owner": "astrid", "root": str(managed),
              "python": str(python), "comfyui_root": str(comfy), "models_root": str(comfy / "models"),
              "custom_nodes_root": str(comfy / "custom_nodes"),
              "capacity_bytes": 10**12 if measured else 10**9,
              "required_disk_bytes": None if measured else 4096}

    def inspect_source(repo, revision, **kwargs):
        assert (repo, revision) == (REPO, commit)
        return {"repo": repo, "commit": revision, "tree": tree, "class_names": ["FixtureNode"],
                "class_files": [], "recipe": {"requirements_txt": None, "pip_no_deps": []},
                "packages": [], "constraints": [], "pyproject_packages": [], "files": [],
                "dynamic_dependencies": False, "submodules": [], "checkout_bytes": 64}

    source = _workflow(root / "workflow.json")
    models = _models(target)
    options = {"target": target, "add": [f"{REPO}@{commit}"] if with_node else [],
               "add_models": models if in_pack_model else models[:3], "source_inspector": inspect_source}
    read = requirements.select_public_producer()[0] if measured else producer.public_plan
    unapproved = read(source, **options)
    records, code = [], None
    if with_node:
        node, = [row for row in unapproved["requirements"] if row["kind"] == "node"]
        code = "code=" + node["approval"]["consent_code"]
        records, valid = requirements._consent_records(unapproved, [code])
        assert valid and records
    plan = read(source, approvals=records, **options) if records else unapproved
    assert plan["gaps"] == []
    log, requests, installs = [], [], []
    blobs = dict(PAYLOADS)

    def serve(request):
        name = request.url.path.rsplit("/", 1)[-1].split(".")[0]
        requests.append(name)
        payload = blobs[name]
        return httpx.Response(200, content=payload, headers={"Content-Length": str(len(payload))})

    def install(managed_target, pack):
        installs.append(copy.deepcopy(pack))
        destination = managed_target.custom_nodes_root / pack["name"]
        _git("clone", "-q", str(upstream), str(destination))
        _git("remote", "set-url", "origin", pack["repository"], cwd=destination)

    def pack_state(managed_target, pack):
        path = managed_target.custom_nodes_root / pack["name"]
        if not path.exists():
            return "missing"
        return "verified" if _git("rev-parse", "HEAD", cwd=path) == pack["revision"] else "mismatch"

    live = dict(target)
    monkeypatch.setattr(requirements, "selected_target", lambda placement: dict(live))
    writers = apply_io.ExactActionWriters(
        managed_target=FakeManaged(target, log), installer=install, pack_state=pack_state,
        http_client=httpx.Client(transport=httpx.MockTransport(serve)))

    if measured:
        # The production binding: raw producer for RS1.5's reread, LiveTarget observer.
        bindings, _ = apply_io.production_bindings(SimpleNamespace(placement="managed"), writers=writers)
    else:
        def observe_target():
            return dict(live)

        bindings = resume.ApplyBindings(
            producer=producer.public_plan, plan_digest=producer.plan_digest, observe_target=observe_target,
            writers=apply_io.action_writers(writers, observe_target), import_entry=import_as_entry,
            target_lock=lambda: writers.lock_for(observe_target()),
            restart_observer=apply_io.restart_observer(writers.restart_witness),
            producer_options={"source_inspector": inspect_source})
    case = SimpleNamespace(root=root, source=source, plan=plan, unapproved=unapproved, code=code,
                           records=records, target=target, live=live, writers=writers, bindings=bindings,
                           requests=requests, installs=installs, blobs=blobs, log=log, producer=producer,
                           contexts=[], measured=measured)

    def snapshot(args):
        # The fresh public plan, as the preview computes it now.
        fresh = read(source, approvals=records, **options) if records else read(source, **options)
        return source, fresh, True, producer.plan_digest

    monkeypatch.setattr(requirements, "apply_snapshot", snapshot)

    def context():
        case.contexts.append(1)
        return CONTEXT

    def build(args):
        return apply_io._production_build(args, live=context, bindings=bindings, writers=writers)

    def apply(*, platform="linux", entry="mine", **flags):
        args = SimpleNamespace(apply=flags.pop("digest", plan["digest"]),
                               consent=flags.pop("consent", [code] if code else []), entry=entry, **flags)
        out, err = io.StringIO(), io.StringIO()
        rc = apply_io.apply_main(args, build=build, output=out, errors=err, platform=platform)
        return rc, json.loads(out.getvalue()), err.getvalue()

    case.build, case.apply = build, apply
    return case


@pytest.fixture
def models(tmp_path, monkeypatch):
    return _case(tmp_path, monkeypatch)


def _model_path(case, name):
    subdir = {"encoder": "encoders", "weights": "checkpoints", "decoder": "vae"}[name]
    return Path(case.target["models_root"]) / subdir / f"{name}.bin"


def _effects(case):
    return sorted(p.relative_to(case.root).as_posix() for p in case.root.rglob("*")
                  if p.is_file() and not p.relative_to(case.root).as_posix().startswith(("upstream/",)))


# -- one ApplyRefused, one label, one coordinator ------------------------------------

def _classes_named(name: str) -> list[str]:
    found = []
    for path in sorted(ASTRID.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found.extend(f"{path.relative_to(ASTRID).as_posix()}:{node.lineno}" for node in ast.walk(tree)
                     if isinstance(node, (ast.ClassDef, ast.FunctionDef)) and node.name == name)
    return found


def test_there_is_one_apply_refusal_class():
    assert ws3.ApplyRefused is resume.ApplyRefused is apply_io.ApplyRefused is enrollment.ApplyRefused
    assert issubclass(resume.ApplyRefused, RecordRefused) and issubclass(resume.ApplyRefused, ValueError)
    defined = _classes_named("ApplyRefused")
    assert len(defined) == 1 and defined[0].startswith("core/generation/requirements_resume.py:")
    refusal = ws3.ApplyRefused("plan_changed", journal="journal")
    assert (refusal.code, refusal.outcome, refusal.journal, refusal.platform) == (
        "plan_changed", None, "journal", None)
    assert resume.ApplyRefused("x", {"status": "refused"}).outcome == {"status": "refused"}


def test_plain_apply_refused_has_no_dynamically_attached_payloads():
    # The payloads are declared on the class and initialised to ``None`` by
    # ``__init__``; a plain refusal carries no payload values until one is attached.
    refusal = resume.ApplyRefused("not_applicable")
    assert refusal.blockers is None and refusal.plan is None and refusal.paths is None
    refusal.blockers = ["gap:example"]
    refusal.plan = {"digest": "0" * 64}
    refusal.paths = {"home_root": "/home", "witness_root": "/witness"}
    assert refusal.blockers == ["gap:example"] and refusal.plan == {"digest": "0" * 64}
    assert refusal.paths == {"home_root": "/home", "witness_root": "/witness"}


def test_there_is_one_platform_label():
    assert ws3.apply_platform is admission.boundary_status is apply_io.apply_platform
    assert ws3.BETA_REPORT_URL == admission.BETA_ISSUE_URL
    assert _classes_named("ApplyPlatform") == [] and _classes_named("apply_platform") == []
    for path in sorted(ASTRID.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "approval_protection" not in text and "not_proven_on_this_platform" not in text, path
    for system in ("darwin", "win32"):
        label = admission.boundary_status(system)
        assert label["notice"] == admission.BETA_NOTICE and "issues/4680" in label["notice"]
        assert "same user" not in label["notice"].lower()  # never a same-user protection claim


def _references(name: str) -> list[str]:
    found = []
    for path in sorted(ASTRID.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Name) and node.id == name
                    or isinstance(node, ast.Attribute) and node.attr == name
                    or isinstance(node, ast.ImportFrom) and any(a.name == name for a in node.names)):
                found.append(path.relative_to(ASTRID).as_posix())
    return sorted(set(found))


def test_only_the_runner_drives_apply():
    # The retained WS-3 reference coordinator and its ApplyIO are defined
    # once and used by no module; the apply command constructs RS1.5's
    # OperationRunner, and only it does.
    assert [row.split(":")[0] for row in _classes_named("apply_requirements")] == [
        "core/generation/requirements_apply.py"]
    assert _references("apply_requirements") == [] and _references("ComposedApplyIO") == []
    assert _references("OperationRunner") == ["core/generation/requirements_apply_io.py"]
    assert [row.split(":")[0] for row in _classes_named("OperationRunner")] == [
        "core/generation/requirements_resume.py"]
    source = Path(apply_io.__file__).read_text(encoding="utf-8")
    assert "OperationRunner(home, bindings)" in source


def test_the_apply_command_runs_only_through_operation_runner(models, monkeypatch):
    enrollment.enroll(CONTEXT)
    calls = []
    for name in ("start", "resume", "inspect"):
        real = getattr(resume.OperationRunner, name)

        def spy(self, *args, _real=real, _name=name, **kwargs):
            calls.append(_name)
            return _real(self, *args, **kwargs)

        monkeypatch.setattr(resume.OperationRunner, name, spy)
    monkeypatch.setattr(ws3, "apply_requirements", lambda *a, **k: pytest.fail("WS-3 coordinator ran"))
    monkeypatch.setattr(ws3, "_apply", lambda *a, **k: pytest.fail("WS-3 coordinator ran"))
    rc, envelope, _ = models.apply()
    assert (rc, envelope["status"], envelope["published"]) == (0, "complete", True)
    assert calls == ["start"]
    assert envelope["boundary"] == envelope["platform"] == admission.boundary_status("linux")


# -- custody, entry and request id -----------------------------------------------------

def test_apply_refuses_until_enrollment_without_runtime_contact_or_writes(models):
    before = _effects(models)
    rc, envelope, _ = models.apply()
    assert (rc, envelope["status"], envelope["reason"]) == (2, "refused", "custody_unavailable")
    assert envelope["plan"] == models.plan and envelope["published"] is False
    assert "requirements-enroll" in envelope["next_step"] and "Nothing was written" in envelope["next_step"]
    assert models.contexts == [] and models.requests == [] and _effects(models) == before
    assert not enrollment.custody_root().exists()  # apply never enrolls


def test_apply_custody_requires_the_enrolled_realm_actor_and_issuer(models, monkeypatch):
    enrollment.enroll(AuthenticatedContext("realm-other", "actor-ws3d", "session-1"))
    rc, envelope, _ = models.apply()
    assert (rc, envelope["reason"]) == (2, "custody_context_mismatch") and models.requests == []
    enrollment.binding_path().unlink()
    for path in sorted(enrollment.custody_root().iterdir()):
        os.rename(path, path.with_name("old-" + path.name))
    old = IssuerIdentity("astrid-agent.requirements-admission", "rs1.5-draft1", "sha256:" + "0" * 64)
    enrollment.enroll(CONTEXT, issuer=old)
    rc, envelope, _ = models.apply()
    assert (rc, envelope["reason"]) == (2, "untrusted_issuer")
    assert enrollment.REENROLL_COMMAND in envelope["next_step"] and "does not carry" in envelope["next_step"]
    assert models.requests == [] and entry_selection(models.root / "entries", "mine") == {"state": "absent"}


def test_the_file_form_needs_a_destination_entry(models):
    enrollment.enroll(CONTEXT)
    for entry in (None, "", "../escape", "-dash", "a" * 129):
        rc, envelope, _ = models.apply(entry=entry)
        assert (rc, envelope["reason"]) == (2, "entry_required")
        assert "ENTRY-only form is not supported" in envelope["next_step"]
    assert models.requests == [] and enrollment.open_home(CONTEXT).custody_view(None)["issuance_state"] == "never_issued"


def test_apply_imports_the_file_into_the_entry_with_a_fresh_request_id(models):
    enrollment.enroll(CONTEXT)
    rc, first, _ = models.apply()
    assert (rc, first["status"], first["published"]) == (0, "complete", True)
    assert first["approved_digest"] == models.plan["digest"] and first["plan"] == models.plan
    assert sorted(models.requests) == ["decoder", "encoder", "weights"]
    for name in ("encoder", "weights", "decoder"):
        assert _model_path(models, name).read_bytes() == PAYLOADS[name]
    assert entry_selection(models.root / "entries", "mine")["state"] == "present"
    receipt = json.loads((resume.selected_revision(models.root / "entries", "mine")
                          / resume.RECEIPT_MEMBER).read_text())
    assert receipt["operation_id"] == first["operation_id"]
    home = enrollment.open_home(CONTEXT)
    header = home.load(first["operation_id"]).header
    assert header["request_id"] == first["request_id"] and len(first["request_id"]) == 32
    assert header["realm_id"] == "realm-ws3d" and header["expected_entry_binding"]["entry_id"] == "mine"
    # A second apply of the same digest gets its own request id and is never a new start.
    # The approved digest is now stale: applying it again is refused, read-only.
    models.requests.clear()
    rc, second, _ = models.apply()
    assert (rc, second["reason"], second["plan"]) == (2, "plan_changed", None) and models.requests == []
    assert "--resume" in second["next_step"]


def test_every_apply_gets_its_own_request_id(models, monkeypatch):
    enrollment.enroll(CONTEXT)
    args = SimpleNamespace(apply=models.plan["digest"], consent=[], entry="mine")
    ids = [models.build(args).request_id for _ in range(3)]
    assert len(set(ids)) == 3 and all(len(value) == 32 and int(value, 16) >= 0 for value in ids)
    args.resume = True
    monkeypatch.setattr(resume.OperationRunner, "inspect", lambda self, **kw: {"approved_plan": models.plan})
    assert models.build(args).request_id is None  # resume never mints a new request


def _first_model(case):
    rows = {row["id"]: row for row in case.plan["requirements"]}
    return rows[case.plan["actions"][0]["requirement"]]["model"]["name"].split(".")[0]


def test_failure_then_resume_by_digest_never_starts_fresh(models):
    enrollment.enroll(CONTEXT)
    first_name = _first_model(models)
    models.blobs[first_name] = b"d" * len(PAYLOADS[first_name])  # same size, other bytes
    rc, first, _ = models.apply()
    assert (rc, first["status"]) == (2, "partial") and first["counts"] == {"done": 0, "failed": 1, "pending": 2}
    assert "--resume" in first["next_step"] and first["published"] is False
    assert not _model_path(models, first_name).exists()
    assert entry_selection(models.root / "entries", "mine") == {"state": "absent"}
    models.blobs[first_name] = PAYLOADS[first_name]
    models.requests.clear()
    # The plan is unchanged, so the same digest is current: a retry with a
    # new request id is still never a new start; it must resume.
    rc, again, _ = models.apply()
    assert (rc, again["reason"]) == (2, "fresh_reset_forbidden") and models.requests == []
    assert "--resume" in again["next_step"] and again["request_id"]
    rc, seen, _ = models.apply(inspect=True)
    assert (rc, seen["status"], seen["request_id"]) == (0, "inspected", None) and models.requests == []
    rc, done, _ = models.apply(resume=True)
    assert (rc, done["status"], done["published"]) == (0, "complete", True)
    assert models.requests[0] == first_name and sorted(models.requests) == ["decoder", "encoder", "weights"]
    assert done["operation_id"] == first["operation_id"]
    rc, invalid, _ = models.apply(recover=True)
    assert (rc, invalid["reason"]) == (2, "invalid_intent")


def test_resume_without_a_recorded_operation_refuses(models):
    enrollment.enroll(CONTEXT)
    for flag in ("resume", "inspect"):
        rc, envelope, _ = models.apply(**{flag: True})
        assert (rc, envelope["reason"]) == (2, "missing_resume_never_fresh") and models.requests == []


def test_reenrollment_does_not_carry_operations_forward(models):
    old = IssuerIdentity("astrid-agent.requirements-admission", "rs1.5-draft1", "sha256:" + "0" * 64)
    enrollment.enroll(CONTEXT, issuer=current_issuer())
    first_name = _first_model(models)
    models.blobs[first_name] = b"d" * len(PAYLOADS[first_name])
    assert models.apply()[1]["status"] == "partial"
    # Simulate the upgrade: the enrolled issuer no longer matches this code.
    binding = enrollment.load_binding()
    path = enrollment.binding_path()
    path.unlink()
    from astrid.core.generation.requirements_custody import _write_new
    from astrid.core.generation.requirements_record import canonical
    _write_new(path, canonical({**binding, "issuer": old.as_dict()}))
    rc, refused, _ = models.apply(resume=True)
    assert (rc, refused["reason"]) == (2, "untrusted_issuer")
    enrollment.enroll(CONTEXT, reenroll=True)
    rc, missing, _ = models.apply(resume=True)
    assert (rc, missing["reason"]) == (2, "missing_resume_never_fresh")
    assert "not carried forward" in missing["next_step"]


def test_beta_label_on_every_runner_outcome(models):
    enrollment.enroll(CONTEXT)
    rc, envelope, err = models.apply(platform="darwin")
    assert (rc, envelope["status"]) == (0, "complete")
    assert envelope["platform"] == envelope["boundary"] == admission.boundary_status("darwin")
    assert envelope["notice"] == admission.BETA_NOTICE and envelope["notice"] in err


# -- WS-3c's measured disk need under the runner ---------------------------------------

def test_downloads_apply_with_the_real_measured_disk_need(models):
    measured = models.plan["target"]["required_disk_bytes"]
    assert models.measured and measured == requirements._required_disk_bytes(models.plan) > 1 << 30
    assert requirements.selected_target("managed")["required_disk_bytes"] is None
    # RS1.5 rereads the approved target with the raw producer, never re-measuring.
    assert models.bindings.producer is requirements.select_public_producer()[0].__wrapped__
    observer = models.bindings.observe_target
    assert isinstance(observer, apply_io.LiveTarget) and observer()["required_disk_bytes"] is None
    enrollment.enroll(CONTEXT)
    rc, envelope, _ = models.apply()
    assert (rc, envelope["status"], envelope["published"]) == (0, "complete", True)
    assert envelope["plan"]["target"]["required_disk_bytes"] == measured
    assert observer.approved == models.plan and observer()["required_disk_bytes"] == measured
    # The comparison is not loosened: a changed live target measures differently.
    models.live["owner"] = "human"
    assert observer()["required_disk_bytes"] is None


def test_resume_after_verified_progress_completes_with_the_measured_target(models):
    enrollment.enroll(CONTEXT)
    rows = {row["id"]: row for row in models.plan["requirements"]}
    last = rows[models.plan["actions"][-1]["requirement"]]["model"]["name"].split(".")[0]
    models.blobs[last] = b"d" * len(PAYLOADS[last])
    rc, first, _ = models.apply()
    assert (rc, first["status"], first["counts"]) == (2, "partial", {"done": 2, "failed": 1, "pending": 0})
    models.blobs[last] = PAYLOADS[last]
    models.requests.clear()
    rc, done, _ = models.apply(resume=True)
    assert (rc, done["status"], done["published"]) == (0, "complete", True)
    assert models.requests == [last] and done["operation_id"] == first["operation_id"]
    assert done["current_digest"] not in (None, models.plan["digest"])
    header = enrollment.open_home(CONTEXT).load(done["operation_id"]).header
    assert header["selected_target_binding"]["target"]["required_disk_bytes"] == (
        models.plan["target"]["required_disk_bytes"])


# -- the WS-3 writers as RS1.5 ActionWriter adapters --------------------------------

def test_model_adapter_hash_mismatch_leaves_no_file_and_resumes(models):
    enrollment.enroll(CONTEXT)
    models.blobs["encoder"] = b"x" * len(PAYLOADS["encoder"])
    rc, first, _ = models.apply()
    assert first["status"] == "partial"
    encoder = _model_path(models, "encoder")
    assert not encoder.exists()
    assert [p.name for p in encoder.parent.iterdir() if not p.name.endswith(".astrid-resume")] == []
    models.blobs["encoder"] = PAYLOADS["encoder"]
    rc, done, _ = models.apply(resume=True)
    assert done["status"] == "complete" and encoder.read_bytes() == PAYLOADS["encoder"]


def test_model_adapter_never_replaces_a_persons_file(models):
    destination = _model_path(models, "weights")
    destination.parent.mkdir(parents=True)
    destination.write_bytes(b"the person's own file")
    with pytest.raises(resume.WriterFailed):
        apply_io.ModelFetchWriter(models.writers, lambda: dict(models.live)).execute(
            *_descriptor(models, "weights"), before_write=lambda: None)
    assert destination.read_bytes() == b"the person's own file" and models.requests == []
    with pytest.raises(apply_io.ApplyRefused) as wrong:
        apply_io.NodeRestoreWriter(models.writers, lambda: dict(models.live)).execute(
            *_descriptor(models, "weights"), before_write=lambda: None)
    assert wrong.value.code == "unsupported_action"


def _descriptor(case, name):
    row = next(row for row in case.plan["requirements"]
               if row["kind"] == "model" and row["model"]["name"] == f"{name}.bin")
    return row["action"], row


def test_a_plan_the_writers_cannot_apply_refuses_before_admission(tmp_path, monkeypatch):
    case = _case(tmp_path, monkeypatch, with_node=True, in_pack_model=True)
    enrollment.enroll(CONTEXT)
    rc, envelope, _ = case.apply()
    assert (rc, envelope["reason"]) == (2, "not_applicable") and envelope["plan"] == case.plan
    assert envelope["blockers"] == ["model_writer_unavailable"]
    assert case.installs == [] and case.requests == []
    assert enrollment.open_home(CONTEXT).custody_view(None)["issuance_state"] == "never_issued"


def test_without_consent_node_code_refuses_before_custody(tmp_path, monkeypatch):
    case = _case(tmp_path, monkeypatch, with_node=True)
    rc, envelope, _ = case.apply(consent=[])
    assert (rc, envelope["reason"]) == (2, "not_authorized") and case.contexts == []
    rc, envelope, _ = case.apply(consent=["user_env"])
    assert (rc, envelope["reason"]) == (2, "not_authorized") and case.installs == []
    monkeypatch.setattr(requirements, "apply_snapshot",
                        lambda args: (case.source, copy.deepcopy(case.plan), False, case.producer.plan_digest))
    rc, envelope, _ = case.apply(consent=["code=000000000000"])
    assert (rc, envelope["reason"]) == (2, "needs_code_consent") and case.installs == []


@NODE_CHECKOUT
def test_node_adapter_uses_admitted_records_and_stops_at_an_unproven_restart(tmp_path, monkeypatch):
    case = _case(tmp_path, monkeypatch, with_node=True)
    enrollment.enroll(CONTEXT)
    rc, first, _ = case.apply()
    assert (rc, first["status"]) == (2, "restart_required")
    assert [pack["name"] for pack in case.installs] == ["FixturePack"]
    assert case.installs[0]["code_approvals"] == case.records  # from the admission record
    assert first["restart"]["barrier"]["prior_process"] is None  # no production witness
    assert "--resume" in first["next_step"] and "never restarts" in first["next_step"]
    assert "cannot yet verify a restart" in first["next_step"]  # no claim that resume will finish
    assert "lock" in case.log and entry_selection(case.root / "entries", "mine") == {"state": "absent"}
    remaining = len(first["blocked"])
    case.requests.clear()
    rc, again, _ = case.apply(resume=True)
    assert (rc, again["status"]) == (2, "restart_required") and len(again["blocked"]) == remaining
    assert len(case.installs) == 1 and case.requests == []
    assert apply_io.UnprovenRestartWitness().observe() is None
    # Without the managed node writer, resume refuses before another action;
    # inspect stays a read-only view.
    case.writers.managed_target = None
    rc, blocked, _ = case.apply(resume=True)
    assert (rc, blocked["reason"], blocked["blockers"]) == (2, "not_applicable", ["node_writer_unavailable"])
    rc, seen, _ = case.apply(inspect=True)
    assert (rc, seen["status"]) == (0, "inspected") and len(case.installs) == 1


def test_production_bindings_map_onto_the_ws3_seams(models, monkeypatch):
    from vibecomfy.entries import import_as_entry

    from astrid.core.generation import asset_alignment

    monkeypatch.setattr(requirements, "selected_target", lambda placement: dict(models.live))
    monkeypatch.setattr(asset_alignment, "selected_target", lambda: models.writers.managed_target)
    bindings, writers = apply_io.production_bindings(SimpleNamespace(placement="managed"))
    public_plan, plan_digest, _ = requirements.select_public_producer()
    # The producer is the preview's own (WS-3c wraps it to bind the measured
    # disk need, so compare the function, not the closure object).
    assert bindings.producer.__qualname__ == public_plan.__qualname__
    assert (bindings.plan_digest, bindings.import_entry) == (plan_digest, import_as_entry)
    assert bindings.observe_target() == models.live and bindings.producer_options == {}
    assert writers.managed_target is models.writers.managed_target
    assert {kind: writer.writer_ref for kind, writer in bindings.writers.items()} == {
        "download_model": "astrid.fetch-models", "restore_node": "astrid.restore-node"}
    assert bindings.restart_observer() is None  # no production restart witness
    with bindings.target_lock():
        assert models.log == ["lock"]
    person = {**models.live, "placement_class": "attached", "owner": "human"}
    monkeypatch.setattr(requirements, "selected_target", lambda placement: dict(person))
    assert apply_io.production_bindings(SimpleNamespace(placement="attached"))[1].managed_target is None
    # The production binding (fetch-models transfers stubbed) applies end to end.
    monkeypatch.setattr(requirements, "selected_target", lambda placement: dict(models.live))
    enrollment.enroll(CONTEXT)
    args = SimpleNamespace(apply=models.plan["digest"], consent=[], entry="mine", placement="managed")
    out = io.StringIO()
    rc = apply_io.apply_main(args, build=lambda a: apply_io._production_build(
        a, live=lambda: CONTEXT, writers=models.writers), output=out, errors=io.StringIO(), platform="linux")
    envelope = json.loads(out.getvalue())
    assert (rc, envelope["status"], envelope["published"]) == (0, "complete", True)
    assert sorted(models.requests) == ["decoder", "encoder", "weights"]


# -- the command line ---------------------------------------------------------------

def test_cli_routes_file_entry_and_intents_to_the_runner(models, monkeypatch, capsys):
    from astrid.core.generation import cli

    seen = []
    real = apply_io._production_build

    def build(args, **kwargs):
        seen.append((args.entry, args.resume, args.inspect, args.recover, list(args.consent)))
        return real(args, live=lambda: CONTEXT, bindings=models.bindings, writers=models.writers)

    monkeypatch.setattr(apply_io, "_production_build", build)
    monkeypatch.setattr(enrollment, "live_context", lambda: CONTEXT)
    assert cli.main(["requirements-enroll", "--json"]) == 0
    enrolled = json.loads(capsys.readouterr().out)
    assert enrolled["status"] == "enrolled" and enrolled["binding"] == enrollment.load_binding()
    assert cli.main(["requirements-enroll"]) == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "custody_already_enrolled"

    digest = models.plan["digest"]
    base = ["requirements", str(models.source), "--apply", digest]
    assert cli.main([*base, "--entry", "mine"]) == 0
    done = json.loads(capsys.readouterr().out)
    assert (done["status"], done["published"]) == ("complete", True)
    assert cli.main([*base, "--inspect"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "inspected"
    assert cli.main([*base, "--resume"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "complete"
    assert seen == [("mine", False, False, False, []), (None, False, True, False, []),
                    (None, True, False, False, [])]
    # --resume and --inspect are one choice; apply-only flags need --apply.
    for argv in ([*base, "--resume", "--inspect"],
                 ["requirements", str(models.source), "--entry", "mine"],
                 ["requirements", str(models.source), "--resume"]):
        assert cli.main(argv) == 2
        refusal = json.loads(capsys.readouterr().out)
        assert refusal["status"] == "blocked" and refusal["issues"][0]["code"] == "input_rejected"
    assert len(seen) == 3


def test_cli_help_names_enrollment_entry_and_resume(capsys):
    from astrid.core.generation import cli

    with pytest.raises(SystemExit):
        cli.main(["requirements", "--help"])
    words = " ".join(capsys.readouterr().out.split())
    for phrase in ("--entry NAME", "--resume", "--inspect", "--recover", "astrid generate requirements-enroll",
                   "an ENTRY-only form is not supported", "a retry is never a new start",
                   "On macOS and Windows apply is a beta: the approval protection is not yet proven there."):
        assert phrase in words, phrase
    assert "requirements-enroll" in cli.subcommand_names()
    with pytest.raises(SystemExit):
        cli.main(["requirements-enroll", "--help"])
    words = " ".join(capsys.readouterr().out.split())
    assert "--reenroll" in words and "not carried forward" in words
    assert "do not protect against other programs running as you" in words


def test_no_cli_apply_path_reaches_the_ws3_reference_coordinator(models, monkeypatch, capsys):
    """Lead ruling #2449 7687896902 (2): profile the actual call path.

    Every apply route is driven through the real ``astrid generate`` argparse
    wiring (console -> gateway -> generation CLI -> requirements.main ->
    apply_main); only the Runtime handshake and the transfer edge are seams.
    No function of the retained WS-3 reference coordinator or its ApplyIO
    runs on any of them, and RS1.5's runner does.
    """
    import sys
    import threading

    from astrid import console

    real = apply_io._production_build
    monkeypatch.setattr(apply_io, "_production_build", lambda args, **kw: real(
        args, live=lambda: CONTEXT, bindings=models.bindings, writers=models.writers))
    monkeypatch.setattr(enrollment, "live_context", lambda: CONTEXT)
    seen: set[tuple[str, str]] = set()

    def profile(frame, event, arg):
        if event == "call":
            seen.add((Path(frame.f_code.co_filename).name, frame.f_code.co_qualname))

    def generate(*argv):
        rc = console.main(["generate", *argv])
        return rc, json.loads(capsys.readouterr().out)

    digest = models.plan["digest"]
    base = ("requirements", str(models.source), "--placement", "managed", "--apply", digest)
    first = _first_model(models)
    outcomes = []
    sys.setprofile(profile)
    threading.setprofile(profile)
    try:
        outcomes.append(generate(*base, "--entry", "mine"))           # before enrollment
        outcomes.append(generate("requirements-enroll"))
        models.blobs[first] = b"d" * len(PAYLOADS[first])
        outcomes.append(generate(*base, "--entry", "mine"))           # initial -> partial
        models.blobs[first] = PAYLOADS[first]
        outcomes.append(generate(*base, "--entry", "mine"))           # never a new start
        outcomes.append(generate(*base, "--inspect"))
        outcomes.append(generate(*base, "--resume"))
    finally:
        sys.setprofile(None)
        threading.setprofile(None)
    assert [(rc, out["status"], out.get("reason")) for rc, out in outcomes] == [
        (2, "refused", "custody_unavailable"), (0, "enrolled", None), (2, "partial", "action_failed"),
        (2, "refused", "fresh_reset_forbidden"), (0, "inspected", None), (0, "complete", None)]
    reference = {("requirements_apply.py", name) for name in (
        "apply_requirements", "_apply", "apply_envelope", "ApprovedSnapshot.capture", "_states", "_result")}
    reference |= {("requirements_apply_io.py", name) for name in (
        "P56Authority.authorize", "ExactActionWriters.execute", "ExactActionWriters._download",
        "ExactActionWriters._restore", "ExactActionWriters.verify", "ExactActionWriters.retryable",
        "ExactActionWriters.restart_ready", "ExactActionWriters.target_lock")}
    reference |= {key for key in seen if key[0] == "requirements_apply_io.py"
                  and key[1].startswith("ComposedApplyIO.")}
    assert seen & reference == set()
    assert {("requirements_resume.py", f"OperationRunner.{name}") for name in ("start", "resume", "inspect")
            } <= seen
    assert {("requirements_apply_io.py", "apply_main"), ("requirements_apply_io.py", "_production_build"),
            ("requirements_apply_io.py", "ModelFetchWriter.execute"), ("requirements.py", "main"),
            ("requirements_enrollment.py", "main")} <= seen

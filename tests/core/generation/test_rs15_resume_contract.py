"""Plan 90 RS1.5: verified partial progress, restart gating, remaining-only resume.

The five-action witness of contract section 6 (astrid-dev ``65b5deba``) runs
against the actual RS1.4 public producer, a real Git checkout for the node
pack, the actual VibeComfy entry publisher and the real receiver files. Only
the external transfer and installer are fakes: no network, GPU or install.

Aliases follow the fixture: A1 encoder, A2 weights, A3 decoder (fails once),
A4 the FixturePack node (``requirements_txt=None``, no pip), A5 a model inside
that pack, which waits for A4. These tests are written to pass on the Linux,
macOS and Windows hosted runners (boundary B): apply, stale digest, partial
failure and hash checks are not platform specific.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.generation import requirements as preview
from astrid.core.generation import requirements_resume as resume
from astrid.core.generation.requirements_admission import (
    BETA_NOTICE,
    AuthenticatedContext,
    binding_sha256,
    boundary_status,
    current_issuer,
    entry_selection,
    target_binding,
)
from astrid.core.generation.requirements_custody import OperationHome
from astrid.core.generation.requirements_record import RecordRefused

REPO = "https://example.test/FixturePack.git"
PAYLOADS = {"encoder": b"E" * 11, "weights": b"W" * 23, "decoder": b"D" * 37, "adapter": b"A" * 5}
GIT = shutil.which("git") or "git"
# Node checkout verification is VibeComfy's observe_node. Its observation tests
# do not run on Windows in VibeComfy CI, so a verified checkout is unqualified
# there: the node witness uses the declared POSIX lane, and the Windows beta
# runs the models-only witness at the end of this module.
NODE_CHECKOUT = pytest.mark.posix_native


def _git(*args, cwd=None):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    return subprocess.run([GIT, "-c", "core.autocrlf=false", "-c", "init.defaultBranch=main",
                           "-c", "user.name=rs15", "-c", "user.email=rs15@example.test", *args],
                          cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _upstream(root: Path, *, ignore_models: bool = True) -> tuple[Path, str, str]:
    repo = root / "upstream" / "FixturePack"
    repo.mkdir(parents=True)
    (repo / "__init__.py").write_bytes(b"NODE_CLASS_MAPPINGS = {'FixtureNode': object}\n")
    if ignore_models:
        (repo / ".gitignore").write_bytes(b"models/\n")
    _git("init", "-q", str(repo))
    _git("add", "-A", cwd=repo)
    _git("commit", "-q", "-m", "fixture", cwd=repo)
    return repo, _git("rev-parse", "HEAD", cwd=repo), _git("rev-parse", "HEAD^{tree}", cwd=repo)


class ModelWriter:
    writer_ref = "fake-model-transfer"

    def __init__(self, log: list[str]):
        self.calls = log
        self.fail: set[str] = set()
        self.during: dict[str, object] = {}

    def execute(self, action, requirement, *, before_write):
        name = requirement["model"]["name"].split(".")[0]
        self.calls.append(name)
        before_write()
        destination = Path(action["destination"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        partial = destination.with_name(destination.name + ".astrid-resume")
        payload = PAYLOADS[name]
        if name in self.fail:
            self.fail.discard(name)
            partial.write_bytes(payload[: len(payload) // 2])
            raise resume.WriterFailed()
        partial.write_bytes(payload)
        os.replace(partial, destination)
        hook = self.during.pop(name, None)
        if hook is not None:
            hook()
        return resume.WriterOutcome()


class NodeWriter:
    writer_ref = "fake-node-restore"

    def __init__(self, upstream: Path, log: list[str]):
        self.upstream = upstream
        self.calls = log
        self.restart = False
        self.fail = False

    def execute(self, action, requirement, *, before_write):
        self.calls.append("FixturePack")
        before_write()
        destination = Path(action["destination"])
        if self.fail:
            # A failed pip step after checkout: the installer's incomplete
            # marker stays. Arbitrary package effects are unknown.
            state = destination.parent / ".vibecomfy-install-state"
            state.mkdir(exist_ok=True)
            (state / "FixturePack.json").write_text(json.dumps({"complete": False, "phase": "pip"}))
            raise resume.WriterFailed()
        _git("clone", "-q", str(self.upstream), str(destination))
        _git("remote", "set-url", "origin", requirement["node"]["repo"], cwd=destination)
        return resume.WriterOutcome(restart_required=self.restart,
                                    required_classes=("FixtureNode",) if self.restart else ())


def _workflow(path: Path) -> Path:
    path.write_text(json.dumps({
        "1": {"class_type": "EmptyImage", "inputs": {"width": 8, "height": 8, "batch_size": 1, "color": 0}},
        "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0], "filename_prefix": "rs15"}},
    }))
    return path


def _models(target: dict) -> list[dict]:
    def row(name, subdir):
        payload = PAYLOADS[name]
        return {"name": f"{name}.bin", "subdir": subdir, "url": f"https://example.test/{name}.bin",
                "sha256": hashlib.sha256(payload).hexdigest(), "size_bytes": len(payload)}
    adapter = row("adapter", None)
    adapter.pop("subdir")
    adapter["target_path"] = "custom_nodes/FixturePack/models/adapter.bin"
    return [row("encoder", "encoders"), row("weights", "checkpoints"), row("decoder", "vae"), adapter]


def _build(tmp_path, monkeypatch, *, ignore_models=True, entry_present=False, with_node=True):
    import httpx
    import vibecomfy.requirements as producer
    from vibecomfy.entries import import_as_entry
    from vibecomfy.node_packs import _install

    root = tmp_path.resolve()
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(root / "entries"))
    monkeypatch.setattr(httpx.Client, "send", lambda *a, **k: pytest.fail("RS1.5 test reached the network"))
    monkeypatch.setattr(_install, "get_known_node_packs", lambda **kwargs: [])
    monkeypatch.setattr(_install, "resolve_node_packs", lambda *args, **kwargs: [])
    upstream, commit, tree = _upstream(root, ignore_models=ignore_models)
    managed = root / "managed"
    comfy = managed / "ComfyUI"
    for directory in (comfy / "models", comfy / "custom_nodes"):
        directory.mkdir(parents=True)
    python = managed / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_bytes(b"#!fixture interpreter bytes\n")
    python.chmod(0o755)
    target = {"placement_class": "local", "location": "local", "owner": "astrid", "root": str(managed),
              "python": str(python), "comfyui_root": str(comfy), "models_root": str(comfy / "models"),
              "custom_nodes_root": str(comfy / "custom_nodes"), "capacity_bytes": 10**9,
              "required_disk_bytes": 4096}

    def inspect_source(repo, revision, **kwargs):
        assert (repo, revision) == (REPO, commit)
        return {"repo": repo, "commit": revision, "tree": tree, "class_names": ["FixtureNode"],
                "class_files": [], "recipe": {"requirements_txt": None, "pip_no_deps": []},
                "packages": [], "constraints": [], "pyproject_packages": [], "files": [],
                "dynamic_dependencies": False, "submodules": [], "checkout_bytes": 64}

    source = _workflow(root / "workflow.json")
    options = {"target": target, "add": [f"{REPO}@{commit}"] if with_node else [],
               "add_models": _models(target) if with_node else _models(target)[:3],
               "source_inspector": inspect_source}
    unapproved = producer.public_plan(source, **options)
    if with_node:
        node, = [row for row in unapproved["requirements"] if row["kind"] == "node"]
        code = "code=" + node["approval"]["consent_code"]
        records, valid = preview._consent_records(unapproved, [code])
        assert valid and records
        plan = producer.public_plan(source, approvals=records, **options)
    else:
        code, records, plan = None, [], unapproved
    assert plan["gaps"] == [] and len(plan["actions"]) == (5 if with_node else 3)
    if entry_present:
        import_as_entry(source, "mine", added_node_refs=[])
    issuer = current_issuer()
    home_root, witness_root = root / "custody" / "home", root / "custody-witness" / "witness"
    home_root.parent.mkdir()
    witness_root.parent.mkdir()
    home_id = OperationHome.enroll(home_root, witness_root, issuer=issuer)
    context = AuthenticatedContext("realm-rs15", "actor-rs15", "session-1")
    home = OperationHome.open(home_root, witness_root, home_id=home_id, home_epoch=1,
                              context=context, issuer=issuer)
    live = dict(target)
    log: list[str] = []  # one ordered writer-call log for both adapters
    models, nodes = ModelWriter(log), NodeWriter(upstream, log)
    restart = {"process": "process-before", "classes": [],
               "target_binding_sha256": binding_sha256(target_binding(plan))}
    imports = []

    def import_entry(*args, **kwargs):
        # Count only imports that selected a revision. Validation-only
        # staging (section 4.1 step 6) aborts in its hook and selects nothing.
        result = import_as_entry(*args, **kwargs)
        imports.append(args[1])
        return result

    bindings = resume.ApplyBindings(
        producer=producer.public_plan, plan_digest=producer.plan_digest,
        observe_target=lambda: dict(live), writers={"download_model": models, "restore_node": nodes},
        import_entry=import_entry, restart_observer=lambda: dict(restart),
        producer_options={"source_inspector": inspect_source})
    case = SimpleNamespace(root=root, source=source, plan=plan, code=code, records=records, target=target,
                           live=live, models=models, nodes=nodes, restart=restart, issuer=issuer,
                           home=home, home_root=home_root, witness_root=witness_root, home_id=home_id,
                           context=context, bindings=bindings, imports=imports, commit=commit,
                           producer=producer, unapproved=unapproved, options=options, upstream=upstream)
    # The frozen schedule is P0's action order (producer ids), with A5 after
    # A4. Map the fixture aliases onto it instead of assuming file names.
    names = {row["id"]: row["model"]["name"].split(".")[0] for row in plan["requirements"]
             if row["kind"] == "model"}
    first = [names[action["requirement"]] for action in plan["actions"]
             if action["kind"] == "download_model" and names[action["requirement"]] != "adapter"]
    case.aliases = {"A1": first[0], "A2": first[1], "A3": first[2], "A4": "FixturePack", "A5": "adapter"}
    case.runner = lambda: resume.OperationRunner(case.home, case.bindings)
    case.start = lambda **kw: case.runner().start(
        case.plan, requested_digest=kw.pop("digest", case.plan["digest"]),
        consent=kw.pop("consent", [case.code] if case.code else []), source=case.source, entry_id="mine",
        request_id=kw.pop("request_id", "1" * 32), issuer=case.issuer, **kw)
    case.resume = lambda **kw: case.runner().resume(requested_digest=case.plan["digest"], **kw)
    return case


@pytest.fixture
def case(tmp_path, monkeypatch):
    return _build(tmp_path, monkeypatch)


def _calls(case):
    return list(case.models.calls)


def _reset(case):
    case.models.calls.clear()
    case.imports.clear()


def _selected(case):
    return entry_selection(case.root / "entries", "mine")


def _model(case, name):
    subdir = {"encoder": "encoders", "weights": "checkpoints", "decoder": "vae"}.get(name)
    target = case.target
    if subdir is None:
        return Path(target["custom_nodes_root"]) / "FixturePack" / "models" / "adapter.bin"
    return Path(target["models_root"]) / subdir / f"{name}.bin"


def _first_partial(case):
    case.models.fail.add(case.aliases["A3"])
    outcome = case.start()
    assert outcome["status"] == "partial"
    return outcome


@NODE_CHECKOUT
def test_five_actions_partial_failure_and_exact_resume(case):
    original = copy.deepcopy(case.plan)
    first = _first_partial(case)
    # Two verified done, one failed with only a private partial, two pending.
    assert first["counts"] == {"done": 2, "failed": 1, "pending": 2}
    a = case.aliases
    names = {row["id"]: row["model"]["name"].split(".")[0] if row["kind"] == "model" else "FixturePack"
             for row in case.plan["requirements"]}
    assert [names[r] for r in first["done"]] == [a["A1"], a["A2"]]
    assert [names[r] for r in first["failed"]] == [a["A3"]]
    assert [names[r] for r in first["pending"]] == ["FixturePack", "adapter"]
    assert _calls(case) == [a["A1"], a["A2"], a["A3"]]
    assert _model(case, a["A1"]).read_bytes() == PAYLOADS[a["A1"]]
    assert not _model(case, a["A3"]).exists()
    assert _model(case, a["A3"]).with_name(f"{a['A3']}.bin.astrid-resume").exists()
    assert not (Path(case.target["custom_nodes_root"]) / "FixturePack").exists()
    assert first["selected_entry"] == {"state": "absent"} and case.imports == []
    assert first["approved_plan"] == original and first["approved_digest"] == original["digest"]
    ids = {name: rid for rid, name in names.items()}
    assert first["known_effects"] == [f"verified_final_model:{ids[a['A1']]}",
                                      f"verified_final_model:{ids[a['A2']]}",
                                      f"private_partial_only_no_final_destination:{ids[a['A3']]}"]
    _reset(case)

    second = case.resume()
    # Only the remaining actions ran; A1/A2 were reverified, never rewritten.
    assert _calls(case) == [a["A3"], "FixturePack", "adapter"]
    assert second["status"] == "complete" and second["counts"] == {"done": 5, "failed": 0, "pending": 0}
    assert second["attempts"][first["failed"][0]] == 2
    assert second["approved_plan"] == original and second["approved_digest"] == original["digest"]
    # The fresh plan after two completed actions truthfully differs from D0.
    assert second["current_digest"] not in (None, original["digest"])
    selected = _selected(case)
    assert selected["state"] == "present" and case.imports == ["mine"]
    revision = resume.selected_revision(case.root / "entries", "mine")
    names = {path.name for path in revision.iterdir()}
    assert {"code-approvals.json", resume.LOCK_MEMBER, resume.ADMISSION_MEMBER, resume.RECEIPT_MEMBER} <= names
    receipt = json.loads((revision / resume.RECEIPT_MEMBER).read_text())
    assert receipt["original_digest"] == original["digest"]
    assert [row["state"] for row in receipt["actions"]] == ["done"] * 5
    for name, digest in receipt["members"].items():
        assert hashlib.sha256((revision / name).read_bytes()).hexdigest() == digest
    approvals = json.loads((revision / "code-approvals.json").read_text())
    assert approvals == case.records
    # A fresh preview is ready with no pending work and its own digest; it
    # never retroactively changes D0.
    fresh = case.producer.public_plan(case.source, approvals=case.records, **case.options)
    assert fresh["actions"] == [] and fresh["digest"] not in (original["digest"], second["current_digest"])
    assert case.producer.plan_digest(case.plan) == original["digest"]

    _reset(case)
    again = case.resume()
    assert again["status"] == "complete" and _calls(case) == [] and case.imports == []


@NODE_CHECKOUT
def test_resume_never_starts_fresh_and_replay_is_not_new(case):
    with pytest.raises(RecordRefused) as missing:
        case.resume()
    assert missing.value.code == "missing_resume_never_fresh"
    _first_partial(case)
    _reset(case)
    replay = case.start()
    assert replay["status"] == "replayed" and _calls(case) == []
    with pytest.raises(RecordRefused) as other:
        case.start(request_id="2" * 32)
    assert other.value.code == "fresh_reset_forbidden" and _calls(case) == []


@NODE_CHECKOUT
def test_initial_digest_and_consent_retry_remain_exact(case):
    stale = case.unapproved["digest"]
    assert stale != case.plan["digest"]
    for kwargs, code in (({"digest": stale}, "plan_changed"),
                         ({"digest": "0" * 64}, "plan_changed"),
                         ({"consent": []}, "needs_code_consent"),
                         ({"consent": ["code=000000000000"]}, "needs_code_consent"),
                         ({"consent": ["code"]}, "needs_code_consent")):
        with pytest.raises(RecordRefused) as exc:
            case.start(**kwargs)
        assert exc.value.code == code
    with pytest.raises(RecordRefused) as unapproved:
        case.runner().start(case.unapproved, requested_digest=stale, consent=[case.code], source=case.source,
                            entry_id="mine", request_id="3" * 32, issuer=case.issuer)
    assert unapproved.value.code == "needs_code_consent"
    assert _calls(case) == [] and _selected(case) == {"state": "absent"}
    assert case.home.custody_view(None)["issuance_state"] == "never_issued"
    assert not any((case.home_root / "operations").iterdir())
    # The exact P56 record and code are retained, and the retry used the same
    # public producer and options: only approvals changed between the reads.
    assert case.plan["inputs"]["approvals"] == case.records
    expected = copy.deepcopy(case.unapproved)
    assert preview._same_retry_evidence(expected, case.plan, case.records)


@NODE_CHECKOUT
def test_restart_stops_then_revalidates(case):
    _first_partial(case)
    case.nodes.restart = True
    _reset(case)
    gated = case.resume()
    assert gated["status"] == "restart_required" and _calls(case) == [case.aliases["A3"], "FixturePack"]
    assert [row for row in gated["blocked"]] and gated["pending"] == [] and case.imports == []
    assert gated["counts"]["done"] == 4 and _selected(case) == {"state": "absent"}
    assert gated["restart"]["barrier"]["prior_process"] == "process-before"
    assert not _model(case, "adapter").exists()

    _reset(case)
    for wrong in ({"process": "process-before", "classes": ["FixtureNode"]},
                  {"process": "process-after", "classes": []},
                  {"process": "process-after", "classes": ["FixtureNode"], "target_binding_sha256": "0" * 64}):
        case.restart.update({"target_binding_sha256": binding_sha256(target_binding(case.plan)), **wrong})
        blocked = case.resume()
        assert blocked["status"] == "restart_required" and _calls(case) == [] and case.imports == []
    case.bindings.restart_observer = None
    assert case.resume()["status"] == "restart_required" and _calls(case) == []
    case.bindings.restart_observer = lambda: (_ for _ in ()).throw(TimeoutError())
    assert case.resume()["status"] == "restart_required" and _calls(case) == []

    case.bindings.restart_observer = lambda: dict(case.restart)
    case.restart.update(process="process-after", classes=["FixtureNode"],
                        target_binding_sha256=binding_sha256(target_binding(case.plan)))
    done = case.resume()
    assert done["status"] == "complete" and _calls(case) == ["adapter"]
    receipt = json.loads((resume.selected_revision(case.root / "entries", "mine")
                          / resume.RECEIPT_MEMBER).read_text())
    assert any(rows[0]["process"] == "process-after" for rows in receipt["restart_evidence"].values())


def _set(mapping, path, value):
    *head, last = path
    for key in head:
        mapping = mapping[key]
    mapping[last] = value


@NODE_CHECKOUT
@pytest.mark.parametrize("mutation", [
    "source_member_bytes", "same_endpoint_different_root", "placement_class_or_owner",
    "interpreter_path", "interpreter_executable_bytes", "model_destination_replaced_parent",
    "selected_entry_changed", "capacity_unknown",
])
def test_changed_binding_refuses_before_remaining_writes(case, mutation):
    _first_partial(case)
    _reset(case)
    before = {name: _model(case, name).exists() for name in PAYLOADS}
    if mutation == "source_member_bytes":
        case.source.write_text(case.source.read_text().replace("rs15", "changed"))
    elif mutation == "same_endpoint_different_root":
        case.live["root"] = str(case.root / "other-root")
    elif mutation == "placement_class_or_owner":
        case.live["owner"] = "human"
    elif mutation == "interpreter_path":
        case.live["python"] = str(Path(case.target["python"]).with_name("python3"))
    elif mutation == "interpreter_executable_bytes":
        Path(case.target["python"]).write_bytes(b"#!replaced interpreter\n")
    elif mutation == "model_destination_replaced_parent":
        vae = _model(case, case.aliases["A3"]).parent
        shutil.rmtree(vae)
        elsewhere = case.root / "elsewhere"
        elsewhere.mkdir()
        vae.symlink_to(elsewhere, target_is_directory=True)
    elif mutation == "selected_entry_changed":
        from vibecomfy.entries import import_as_entry
        import_as_entry(case.source, "mine")
    elif mutation == "capacity_unknown":
        case.live["capacity_bytes"] = None
    selected = _selected(case)
    with pytest.raises(resume.ApplyRefused) as exc:
        case.resume()
    assert exc.value.outcome["status"] == "refused"
    assert _calls(case) == [] and case.imports == [] and _selected(case) == selected
    assert {name: _model(case, name).exists() for name in PAYLOADS} == before
    assert exc.value.outcome["approved_plan"] == case.plan
    assert exc.value.outcome["counts"] == {"done": 2, "failed": 1, "pending": 2}


@NODE_CHECKOUT
def test_changed_source_during_slow_work_stops_next_write(case):
    a1, a2 = case.aliases["A1"], case.aliases["A2"]
    case.models.during[a1] = lambda: case.source.write_text("{}")
    with pytest.raises(resume.ApplyRefused) as exc:
        case.start()
    assert exc.value.code == "source_capture_unverified"
    assert _calls(case) == [a1] and not _model(case, a2).exists()
    # The completed effect is still reported truthfully.
    assert len(exc.value.outcome["done"]) == 1 and case.imports == []


@NODE_CHECKOUT
@pytest.mark.parametrize("damage", ["changed_bytes", "missing", "node_working_bytes", "node_git_view"])
def test_completed_effects_are_reverified_before_resume(case, damage):
    case.nodes.restart = True
    _first_partial(case)
    case.resume()  # A3 and A4 done, waiting on restart
    _reset(case)
    case.restart.update(process="process-after", classes=["FixtureNode"])
    a1, a2 = case.aliases["A1"], case.aliases["A2"]
    if damage == "changed_bytes":
        _model(case, a1).write_bytes(b"X" * len(PAYLOADS[a1]))
    elif damage == "missing":
        _model(case, a2).unlink()
    elif damage == "node_working_bytes":
        (Path(case.target["custom_nodes_root"]) / "FixturePack" / "__init__.py").write_text("changed\n")
    else:
        _git("update-index", "--skip-worktree", "__init__.py",
             cwd=Path(case.target["custom_nodes_root"]) / "FixturePack")
    with pytest.raises(resume.ApplyRefused) as exc:
        case.resume()
    assert exc.value.code == "completed_effect_unverified"
    assert _calls(case) == [] and case.imports == [] and _selected(case) == {"state": "absent"}
    # No repair: the damaged effect is left for the person to inspect.
    if damage == "missing":
        assert not _model(case, a2).exists()


@NODE_CHECKOUT
def test_valid_unchanged_effects_resume(case):
    _first_partial(case)
    _reset(case)
    assert case.resume()["status"] == "complete"


@NODE_CHECKOUT
def test_untracked_nested_model_refuses_but_tracked_ignore_is_the_control(tmp_path, monkeypatch):
    case = _build(tmp_path, monkeypatch, ignore_models=False)
    with pytest.raises(resume.ApplyRefused) as exc:
        case.start()
    # A5 made the approved checkout dirty, so A4 no longer verifies.
    assert exc.value.code == "completed_effect_unverified"
    assert case.imports == [] and _selected(case) == {"state": "absent"}


@NODE_CHECKOUT
def test_failed_pip_effects_require_verified_recovery(case):
    _first_partial(case)
    case.nodes.fail = True
    _reset(case)
    outcome = case.resume()
    assert outcome["status"] == "manual_recovery" and _calls(case) == [case.aliases["A3"], "FixturePack"]
    node_id = next(row["id"] for row in case.plan["requirements"] if row["kind"] == "node")
    assert outcome["indeterminate"] == [node_id]
    assert f"installer_effects_unknown:{node_id}" in outcome["known_effects"]
    sentinel = Path(case.target["custom_nodes_root"]) / ".vibecomfy-install-state" / "FixturePack.json"
    assert sentinel.exists()
    case.nodes.fail = False
    _reset(case)
    for recover in (False, True):
        with pytest.raises(resume.ApplyRefused) as exc:
            case.resume(recover=recover)
        assert exc.value.code == "indeterminate_manual"
    # No retry, no sentinel clearing, no claimed rollback, R0 kept.
    assert _calls(case) == [] and sentinel.exists() and _selected(case) == {"state": "absent"}


@NODE_CHECKOUT
def test_interrupted_model_intent_needs_explicit_verified_recovery(case):
    a1 = case.aliases["A1"]
    case.models.during[a1] = lambda: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        case.start()
    _reset(case)
    with pytest.raises(resume.ApplyRefused) as exc:
        case.resume()
    assert exc.value.code == "indeterminate_manual" and _calls(case) == []
    done = case.resume(recover=True)
    # The bytes were verified independently, so only the other four ran.
    assert done["status"] == "complete" and a1 not in _calls(case) and len(_calls(case)) == 4


@NODE_CHECKOUT
@pytest.mark.parametrize("point", [
    "staged_bundle_validation", "staged_p56_approval_write", "staged_lock_write",
    "staged_action_receipt_write", "final_target_or_authority_recheck", "selected_manifest_replace",
])
def test_receipts_and_selection_publish_together(case, point):
    with pytest.MonkeyPatch.context() as faults:
        _inject_publication_fault(case, faults, point)
        with pytest.raises(resume.ApplyRefused) as exc:
            case.start()
    outcome = exc.value.outcome
    # All five effects stay reported; nothing partial was selected.
    assert outcome["counts"]["done"] == 5 and outcome["selected_entry"] == {"state": "absent"}
    assert outcome["status"] == "refused" and outcome["known_effects"]
    assert not (case.root / "entries" / "mine").exists()
    assert list((case.root / "entries").glob(".entry-stage-*")) == []
    case.live.pop("device", None)
    _reset(case)
    finished = case.resume()
    assert finished["status"] == "complete" and _calls(case) == [] and case.imports == ["mine"]
    assert resume.verify_selected_publication(finished["publication"]["ref"], finished["operation_id"])


def _inject_publication_fault(case, monkeypatch, point):
    from astrid.core.generation import node_approvals

    real_write = resume._write_member
    if point == "staged_bundle_validation":
        real_require = node_approvals.require_approved_nodes

        def require(*args, **kwargs):
            # Pass the pre-action validation; fail the publication-time one.
            if len(case.models.calls) == 5:
                raise ValueError("unapproved")
            return real_require(*args, **kwargs)

        monkeypatch.setattr(node_approvals, "require_approved_nodes", require)
    elif point == "staged_p56_approval_write":
        monkeypatch.setattr(node_approvals, "write_entry_approvals",
                            lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    elif point in ("staged_lock_write", "staged_action_receipt_write", "final_target_or_authority_recheck"):
        name = {"staged_lock_write": resume.LOCK_MEMBER}.get(point, resume.RECEIPT_MEMBER)

        def write(path, value):
            if path.name == name:
                if point == "final_target_or_authority_recheck":
                    real_write(path, value)
                    case.live["device"] = "changed"
                    return
                raise OSError("disk")
            real_write(path, value)

        monkeypatch.setattr(resume, "_write_member", write)
    else:
        real_rename = os.rename

        def rename(source, destination, *args, **kwargs):
            if Path(destination) == case.root / "entries" / "mine":
                raise OSError("swap")
            return real_rename(source, destination, *args, **kwargs)

        monkeypatch.setattr(os, "rename", rename)


@NODE_CHECKOUT
def test_selection_race_and_crash_windows_are_idempotent(tmp_path, monkeypatch):
    from vibecomfy.entries import import_as_entry

    case = _build(tmp_path, monkeypatch, entry_present=True)
    r0 = _selected(case)
    case.models.during["adapter"] = lambda: import_as_entry(case.source, "mine", replace=True)
    with pytest.raises(resume.ApplyRefused) as race:
        case.start()
    assert race.value.code == "preserve_concurrent_selection"
    r_other = _selected(case)
    assert r_other != r0 and r_other["state"] == "present"
    _reset(case)
    with pytest.raises(resume.ApplyRefused):
        case.resume()
    assert _selected(case) == r_other and _calls(case) == []


@NODE_CHECKOUT
def test_crash_after_selection_before_acknowledgement(case):
    real_append = OperationHome.append

    def crash(self, operation, kind, **fields):
        if kind == "publication_observed":
            raise KeyboardInterrupt
        return real_append(self, operation, kind, **fields)

    with pytest.MonkeyPatch.context() as faults:
        faults.setattr(OperationHome, "append", crash)
        with pytest.raises(KeyboardInterrupt):
            case.start()
    published = _selected(case)
    _reset(case)
    seen = case.resume()
    assert seen["status"] == "published_unacknowledged" and _calls(case) == [] and case.imports == []
    assert _selected(case) == published
    acknowledged = case.resume(recover=True)
    assert acknowledged["status"] == "complete" and case.imports == [] and _selected(case) == published


@NODE_CHECKOUT
def test_apply_transport_preserves_public_snapshot(case):
    first = _first_partial(case)
    assert first["approved_plan"] == case.plan and first["boundary"] == boundary_status()
    serialized = json.loads(json.dumps(first))
    assert case.producer.plan_digest(serialized["approved_plan"]) == case.plan["digest"]
    from astrid.core.contracts.errors import redact_credential_data
    assert redact_credential_data(first) == first
    if sys.platform.startswith("linux"):
        assert first["boundary"]["beta"] is False and first["boundary"]["notice"] is None
    else:
        assert first["boundary"]["beta"] is True and first["boundary"]["notice"] == BETA_NOTICE


def test_beta_notice_names_the_tracking_issue_and_never_claims_proof():
    for platform in ("darwin", "win32"):
        status = boundary_status(platform)
        assert status["beta"] is True and status["protected_boundary"] == "not_proven"
        assert "not proven" in status["notice"] and "issues/4680" in status["notice"]
    assert boundary_status("linux")["protected_boundary"] == "qualified_on_linux_hosted_ci"


@NODE_CHECKOUT
def test_unexplained_fresh_plan_difference_refuses_before_writes(case):
    _first_partial(case)
    _reset(case)
    # A person creates the pack directory by hand: the bindings still match,
    # but the fresh public plan now observes a conflict no receipt explains.
    human = Path(case.target["custom_nodes_root"]) / "FixturePack"
    human.mkdir()
    (human / "notes.txt").write_text("mine\n")
    with pytest.raises(resume.ApplyRefused) as exc:
        case.resume()
    assert exc.value.code == "effect_reconciliation_unproved"
    assert _calls(case) == [] and (human / "notes.txt").read_text() == "mine\n"
    assert exc.value.outcome["current_digest"] is None and exc.value.outcome["approved_plan"] == case.plan


@NODE_CHECKOUT
def test_reconciliation_is_closed_and_never_copies_the_actual_diff(case):
    first = _first_partial(case)
    rows = {row["id"]: row for row in case.plan["requirements"]}
    done = first["done"]
    verified = {}
    for requirement in done:
        payload = _model(case, rows[requirement]["model"]["name"].split(".")[0]).read_bytes()
        verified[requirement] = {"sha256": hashlib.sha256(payload).hexdigest(), "size_bytes": len(payload)}
    current = case.producer.public_plan(case.source, approvals=case.records, **case.options)
    digest = case.producer.plan_digest
    report = resume.reconcile(case.plan, current, verified, plan_digest=digest)
    assert report["current_digest"] == current["digest"] != case.plan["digest"]
    assert report["unaccounted_differences"] == [] and report["explained_differences"]
    paths = {row["path"] for row in report["explained_differences"]}
    assert any(path.startswith("/requirements/") for path in paths)
    assert {path.split("/")[1] for path in paths} <= {"requirements", "actions", "bytes"}
    # Missing one verified effect, an extra unverified claim, or any change
    # to approvals, observations or gaps is unaccounted.
    for claimed in ({k: v for k, v in list(verified.items())[:1]},
                    {**verified, first["failed"][0]: {"sha256": "0" * 64, "size_bytes": 1}}):
        with pytest.raises(RecordRefused) as exc:
            resume.reconcile(case.plan, current, claimed, plan_digest=digest)
        assert exc.value.code == "effect_reconciliation_unproved"
    for path in (("inputs", "approvals"), ("target_observed", "root"), ("gaps",)):
        changed = copy.deepcopy(current)
        _set(changed, path, [] if path == ("gaps",) else {"state": "unknown"})
        if path == ("gaps",):
            changed["gaps"] = [{"code": "package_observation_unknown", "state": "unknown",
                                "who": "agent", "requirement": None}]
        changed["digest"] = digest(changed)
        with pytest.raises(RecordRefused):
            resume.reconcile(case.plan, changed, verified, plan_digest=digest)
    tampered = copy.deepcopy(current)
    tampered["bytes"]["known_download"] += 1
    with pytest.raises(RecordRefused) as integrity:
        resume.reconcile(case.plan, tampered, verified, plan_digest=digest)
    assert integrity.value.code == "original_plan_integrity_mismatch"


@pytest.fixture
def models_only(tmp_path, monkeypatch):
    return _build(tmp_path, monkeypatch, with_node=False)


def test_every_platform_models_apply_partial_failure_and_resume(models_only):
    """Boundary B: the same apply/partial-failure witness on every hosted runner."""
    case = models_only
    first = _first_partial(case)
    assert first["counts"] == {"done": 2, "failed": 1, "pending": 0}
    a = case.aliases
    assert _calls(case) == [a["A1"], a["A2"], a["A3"]]
    assert not _model(case, a["A3"]).exists() and first["selected_entry"] == {"state": "absent"}
    assert first["boundary"] == boundary_status()
    _reset(case)
    done = case.resume()
    assert done["status"] == "complete" and _calls(case) == [a["A3"]]
    assert done["approved_plan"] == case.plan and done["current_digest"] != case.plan["digest"]
    assert resume.verify_selected_publication(done["publication"]["ref"], done["operation_id"])


def test_every_platform_stale_digest_and_changed_hash_refuse(models_only):
    case = models_only
    with pytest.raises(RecordRefused) as stale:
        case.start(digest="0" * 64)
    assert stale.value.code == "plan_changed" and _calls(case) == []
    _first_partial(case)
    _reset(case)
    a1 = case.aliases["A1"]
    _model(case, a1).write_bytes(b"X" * len(PAYLOADS[a1]))
    with pytest.raises(resume.ApplyRefused) as changed:
        case.resume()
    assert changed.value.code == "completed_effect_unverified"
    assert _calls(case) == [] and _selected(case) == {"state": "absent"}
    with pytest.raises(RecordRefused) as other:
        case.runner().resume(requested_digest="0" * 64)
    assert other.value.code == "missing_resume_never_fresh"


@NODE_CHECKOUT
def test_restart_barrier_is_recorded_even_without_an_observer(case):
    _first_partial(case)
    case.nodes.restart = True
    case.bindings.restart_observer = None
    _reset(case)
    gated = case.resume()
    assert gated["status"] == "restart_required" and gated["restart"]["barrier"]["prior_process"] is None
    # An unknown prior process can never be shown to have been replaced.
    case.bindings.restart_observer = lambda: dict(case.restart)
    case.restart.update(process="process-after", classes=["FixtureNode"])
    _reset(case)
    assert case.resume()["status"] == "restart_required" and _calls(case) == [] and case.imports == []


@NODE_CHECKOUT
def test_unapproved_retained_ref_stops_before_admission_and_target_actions(tmp_path, monkeypatch):
    from vibecomfy.entries import import_as_entry

    case = _build(tmp_path, monkeypatch)
    # The saved entry retains a node reference this plan never approved.
    import_as_entry(case.source, "mine", add=["https://example.test/RetainedPack.git@" + "c" * 40])
    selected = _selected(case)
    before = sorted(path.name for path in (case.root / "entries" / "mine").iterdir())
    with pytest.raises(RecordRefused) as exc:
        case.start()
    assert exc.value.code == "staged_bundle_unapproved"
    assert _calls(case) == [] and _selected(case) == selected
    assert sorted(path.name for path in (case.root / "entries" / "mine").iterdir()) == before
    assert case.home.custody_view(None)["issuance_state"] == "never_issued"
    assert not any((case.home_root / "operations").iterdir())

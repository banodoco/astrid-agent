"""WS-9 / RS1.4 paired public CLI proof.

These tests need the actual joined VibeComfy public producer checkout, not the
old packaged pin. The SAM source read is the reviewed recorded Git evidence;
no test substitutes a producer result, installs anything or runs a workflow.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.contracts.errors import redact_credential_data
from astrid.core.generation import cli, requirements
from astrid.core.generation.preflight import GenerationReadinessError, generation_error, readiness_envelope

SAM_REPO = "https://github.com/ethanfel/ComfyUI-SAM-Audio.git"
SAM_COMMIT = "3cfbd03da3019c7252ba13efd5694b1b2ff487e5"
COUNTS = [{"name": "max_tokens", "kind": "nonnegative_integer", "value": 12},
          {"name": "token_count", "kind": "nonnegative_integer", "value": 4}]


SAM_DRY_RUN_FIXTURE = Path(__file__).parent / "fixtures" / "sam.requirements-dry-run.expected.json"
# WS-3c regeneration: the plan target now binds required_disk_bytes (null for SAM).
# Old digest 956a7bd910a4f3038b0f8a97cb59280e9c17982475bc176a258af2e528b1b402;
# new digest 63d955ca86dcc14ee69c3bf6ec40aee844be5ed3fa0a9b9ec64fe6268ec6c6a5.
SAM_DRY_RUN_DIGEST = "65451cccf98a627d0758300d25e334c0a0f362a8bfd3da3391ec279ca747b875"


def snapshot(root):
    """Observe contents, path kind, mode and mtime, not read-induced atime."""
    result = {}
    for path in [root, *sorted(root.rglob("*"))]:
        meta = path.lstat()
        if stat.S_ISLNK(meta.st_mode):
            value = ("link", os.readlink(path))
        elif stat.S_ISREG(meta.st_mode):
            value = ("file", hashlib.sha256(path.read_bytes()).hexdigest())
        elif stat.S_ISDIR(meta.st_mode):
            value = ("directory",)
        else:
            raise AssertionError(f"unexpected test path: {path}")
        result[str(path)] = (*value, meta.st_mode, meta.st_mtime_ns)
    return result


def _json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def _digest(value):
    return hashlib.sha256(b"vibecomfy.requirements-plan.v1\0" +
                          _canonical({k: v for k, v in value.items() if k != "digest"})).hexdigest()


def test_preview_parser_repeated_inputs_and_apply_help(capsys):
    # Replaces test_preview_parser_repeated_inputs_and_no_apply's retired
    # "--apply" not in help assertion (Lead ruling #2449 7683642196).
    from astrid.core.generation.requirements_apply import BETA_REPORT_URL

    args = cli._parser(include_requirements=True).parse_args(["requirements", "workflow.json", "--placement", "managed",
        "--add", SAM_REPO + "@main", "--add", SAM_REPO + "@" + SAM_COMMIT,
        "--add-model", "checkpoints/m.safetensors=https://example.test/m#" + "a" * 64,
        "--consent", "code=0123456789ab", "--dry-run", "--json"])
    assert args.source == "workflow.json" and args.placement == "managed"
    assert args.add == [SAM_REPO + "@main", SAM_REPO + "@" + SAM_COMMIT]
    assert args.add_model == ["checkpoints/m.safetensors=https://example.test/m#" + "a" * 64]
    assert args.consent == ["code=0123456789ab"] and args.dry_run and args.json
    assert args.apply is None
    applied = cli._parser(include_requirements=True).parse_args(["requirements", "workflow.json",
        "--apply", "a" * 64, "--consent", "code=0123456789ab"])
    assert applied.apply == "a" * 64 and applied.consent == ["code=0123456789ab"] and not applied.dry_run
    assert "requirements" in cli.subcommand_names()
    with pytest.raises(SystemExit) as exc:
        cli.main(["requirements", "--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "--add-model" in help_text and "--dry-run" in help_text
    words = " ".join(help_text.split())
    assert "--apply DIGEST" in words and "Install exactly the approved plan with this digest." in words
    assert "--consent {user_env,code}" in words and "--consent code=CODE" in words
    assert "outside the catalog or baked pins" in words
    assert "Beta on macOS and Windows" in words
    assert "On macOS and Windows apply is a beta: the approval protection is not yet proven there." in words
    assert "Report problems at " + BETA_REPORT_URL in help_text  # the link is never wrapped


def _invoke(root, capsys, args):
    from astrid import console

    before = snapshot(root)
    rc = console.main(["generate", "requirements", *args])
    capture = capsys.readouterr()
    assert snapshot(root) == before
    payload = json.loads(capture.out)
    assert rc == (2 if payload["status"] in ("blocked", "refused") else 0)
    return payload, capture


def test_preproducer_pin_refuses_without_plan_or_writes(tmp_path, monkeypatch, capsys):
    source = tmp_path / "workflow.json"
    source.write_text("{}")
    monkeypatch.setitem(sys.modules, "vibecomfy.requirements", None)
    payload, _ = _invoke(tmp_path, capsys, [str(source), "--placement", "managed"])
    assert payload["status"] == "blocked" and payload["issues"][0]["code"] == "missing_dependency"
    assert "plan" not in payload


@pytest.mark.parametrize("kind", ["entry-id", "entry-dir", "manifest", "python", "alias"])
def test_unsupported_cli_modes_refuse_before_producer_or_target(tmp_path, monkeypatch, capsys, kind):
    entry = tmp_path / "entries" / "saved"
    bundle = entry / "bundle"
    bundle.mkdir(parents=True)
    marker = tmp_path / "must-not-execute"
    workflow = bundle / "workflow.py"
    workflow.write_text(f"from pathlib import Path\nPath({str(marker)!r}).write_text('executed')\n")
    manifest = entry / "entry.json"
    manifest.write_text(json.dumps({"id": "saved", "bundle": "bundle"}))
    alias = tmp_path / "workflow.json"
    alias.symlink_to(manifest)
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(entry.parent))
    monkeypatch.setattr(requirements, "select_public_producer", lambda: pytest.fail("unsupported mode reached producer"))
    monkeypatch.setattr(requirements, "selected_target", lambda _: pytest.fail("unsupported mode reached target"))
    value = {"entry-id": "saved", "entry-dir": str(entry), "manifest": str(manifest),
             "python": str(workflow), "alias": str(alias)}[kind]
    payload, _ = _invoke(tmp_path, capsys, [value, "--placement", "managed", "--json"])
    assert payload["status"] == "blocked" and payload["issues"][0]["code"] == "public_plan_unsupported_mode"
    assert "plan" not in payload and not marker.exists()


def test_in_memory_source_is_explicitly_unsupported():
    with pytest.raises(GenerationReadinessError) as exc:
        requirements.resolve_source({"1": {"class_type": "EmptyImage", "inputs": {}}})
    assert exc.value.to_envelope()["issues"][0]["code"] == "public_plan_unsupported_mode"


@pytest.mark.parametrize("flag", ["--apply", "--job"])
def test_invalid_cli_arguments_do_not_echo_unadmitted_value(tmp_path, capsys, monkeypatch, flag):
    monkeypatch.setattr(cli, "_job_command", lambda *args, **kwargs: pytest.fail("preview admitted job file"))
    source = tmp_path / "workflow.json"
    source.write_text("{}")
    sentinel = "fixture-only-not-a-real-password"
    payload, capture = _invoke(tmp_path, capsys, [
        str(source), flag, "https://name:" + sentinel + "@example.test/path"])
    assert payload["status"] == "blocked" and "plan" not in payload
    assert sentinel not in capture.out + capture.err


@pytest.fixture
def public_case(tmp_path, monkeypatch):
    from astrid.core import user_state
    from astrid.core.generation import asset_alignment
    from astrid.sdk.client import AstridClient
    from tests.core.generation.test_targets import _managed_metadata
    import httpx
    import vibecomfy
    import vibecomfy.requirements as producer
    from vibecomfy import custom_node_refs
    from vibecomfy.node_packs import _install
    from vibecomfy.requirements import _sources

    # Assert a real paired producer and fixtures; missing dependency is not a
    # skip or a substitute producer. Orchestrator records the actual pin.
    assert callable(producer.public_plan) and callable(producer.plan_digest)
    checkout = Path(vibecomfy.__file__).resolve().parent.parent
    assert Path(producer.__file__).resolve().is_relative_to(checkout)
    files = checkout / "tests" / "fixtures" / "requirements"
    assert (files / "public-fields.workflow.api.json").is_file()
    root = tmp_path.resolve()
    # conftest already owns tmp_path/home; don't recreate it or assume the
    # installed Runtime module's parent is a Git checkout.
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(root / "entries"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(root / "preview-cache"))
    monkeypatch.delenv("VIBECOMFY_COMFYUI_URL", raising=False)
    monkeypatch.chdir(root)
    managed, _receipt = _managed_metadata(root)
    # The installed receipt uses the recipe's ComfyUI layout, not root/models.
    (managed / "runtime" / "ComfyUI" / "models").mkdir(parents=True)
    actual = asset_alignment.selected_target()
    python = Path(actual.python)
    python.parent.mkdir(parents=True)
    python.symlink_to(Path(sys.executable).resolve())
    assert actual.root == managed and actual.models_root.is_dir()
    assert not actual.custom_nodes_root.exists()  # unknown capacity, not fake zero

    def forbidden(*args, **kwargs):
        pytest.fail("read-only requirements preview attempted an effect or live network")

    monkeypatch.setattr(httpx.Client, "send", forbidden)
    monkeypatch.setattr(AstridClient, "open_from_launcher", forbidden)
    monkeypatch.setattr(AstridClient, "open_existing_from_launcher", forbidden)
    monkeypatch.setattr(asset_alignment, "align", forbidden)
    monkeypatch.setattr(_install, "install_required_packs", forbidden)
    # SAM is explicitly unlisted in this recorded exact-tree witness.
    monkeypatch.setattr(_install, "get_known_node_packs", lambda **kwargs: [])
    monkeypatch.setattr(_install, "resolve_node_packs", lambda *args, **kwargs: [])
    git_calls = []
    real_run = subprocess.run

    def recorded_run(argv, **kwargs):
        if argv and argv[0] == "git" and "ls-remote" in argv:
            assert argv == [
                "git", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
                "ls-remote", "--exit-code", "--", SAM_REPO,
                "refs/heads/main", "refs/tags/main", "refs/tags/main^{}",
            ]
            assert kwargs["check"] is True and kwargs["timeout"] == 30
            git_calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, (files / "sam.ref.txt").read_text(), "")
        return real_run(argv, **kwargs)

    def inspect_source(repo, commit, **kwargs):
        assert (repo, commit) == (SAM_REPO, SAM_COMMIT)
        assert kwargs.get("requirements_txt") in (None, "requirements.txt")
        return _json(files / "sam.source-inspection.json")

    monkeypatch.setattr(custom_node_refs.subprocess, "run", recorded_run)
    monkeypatch.setattr(_sources, "inspect_source", inspect_source)
    calls = []
    public_plan = producer.public_plan

    def observed(source, **options):
        record = {"source": source, "options": copy.deepcopy(options)}
        calls.append(record)
        value = public_plan(source, **options)  # actual production callable
        record["plan"] = copy.deepcopy(value)
        return value

    monkeypatch.setattr(producer, "public_plan", observed)

    class ReadOnlyStore:
        def __init__(self):
            self.reads = []

        def get_user_app_state(self, key):
            self.reads.append(key)
            assert key == "generation"
            return {"content": None, "version": 0}

    store = ReadOnlyStore()
    with user_state.using(store):
        yield SimpleNamespace(root=root, managed=managed, actual=actual, python=python,
                              files=files, producer=producer, calls=calls, git_calls=git_calls, store=store)


def _assert_gap_fixes(payload):
    fixes = {fix["id"]: fix for fix in payload["fixes"]}
    assert len(fixes) == len(payload["fixes"])
    model_ids = {row["id"] for row in payload["plan"]["requirements"] if row["kind"] == "model"}
    reports = {}
    linked = []
    for issue in payload["issues"]:
        details = issue["details"]
        gap = details.get("gap")
        if gap is None:
            continue
        fix_id, = issue["fix_ids"]
        fix = fixes[fix_id]
        linked.append(fix_id)
        # Eligibility comes from the original producer gap, not the presence
        # of an advisory field (which could itself be missing or misplaced).
        kind = ("node_packs" if gap["code"] == "node_class_unresolved" else
                "models" if gap["requirement"] in model_ids else None)
        expected_details = {"gap": gap, "state": gap["state"]}
        if kind is None:
            assert fix["who"] == gap["who"]
            assert fix["details"] == {}
        else:
            if kind not in reports:
                report = details["reconciliation"]
                assert report["kind"] == kind
                assert report["selection_required"] is True and report["runnable"] is False
                reports[kind] = fix_id
                expected_details["reconciliation"] = report
            else:
                expected_details["reconciliation_ref"] = reports[kind]
            assert fix["who"] == "human" and fix["scope"] == "read_only"
            assert fix["details"] == {"selection_required": True, "runnable": False,
                                      "reconciliation_ref": reports[kind]}
            argv = fix["instruction"]["then_argv"]
            assert argv[:3] == ["astrid", "generate", "requirements"]
            assert not any(part.split("=", 1)[0] in ("--apply", "--consent") for part in argv)
        assert details == expected_details
    assert len(linked) == len(set(linked)) and set(linked) == set(fixes)


def _command(case, capsys, *args):
    payload, capture = _invoke(case.root, capsys, list(args))
    assert "plan" in payload, capture.err
    value = payload["plan"]
    assert value == case.calls[-1]["plan"]  # full original producer result, not a reconstruction
    assert value["digest"] == case.producer.plan_digest(value) == _digest(value)
    assert payload["target"] == value["target"]
    assert redact_credential_data(payload) == payload
    from astrid import mcp_server
    result = mcp_server._cli_result(subprocess.CompletedProcess([], 2 if payload["status"] == "blocked" else 0,
                                                                capture.out, capture.err))
    assert result["structuredContent"] == payload and result["isError"] == (payload["status"] == "blocked")
    if payload["status"] == "blocked":
        assert generation_error(payload).to_envelope() == payload
        assert all(fix["who"] in ("human", "agent") for fix in payload["fixes"])
        _assert_gap_fixes(payload)
        assert all(any(issue["details"].get("gap") == gap for issue in payload["issues"])
                   for gap in value["gaps"])
    # Actual public argv/exit/JSON/digest from the CLI, no fabricated receipt.
    with capsys.disabled():
        print("WS9_COMMAND_RECEIPT", json.dumps({
            "argv": ["astrid", "generate", "requirements", *args],
            "exit": 2 if payload["status"] == "blocked" else 0,
            "json": payload, "digest": value["digest"], "unchanged": True,
        }, sort_keys=True))
    return payload


def test_actual_public_counts_normal_blocked_transport_and_source_binding(public_case, capsys):
    case = public_case
    source = case.root / "public-fields.json"
    source.write_bytes((case.files / "public-fields.workflow.api.json").read_bytes())
    original = _command(case, capsys, str(source), "--placement", "managed", "--json", "--dry-run")
    assert original["status"] == "ready"
    value = original["plan"]
    assert value["workflow"]["semantic"]["schema"] == "vibecomfy.public-workflow-counts.v1"
    assert value["workflow"]["semantic"]["nodes"] == [{"index": 0, "public_inputs": COUNTS}]
    assert value["workflow"]["members"] == [{"name": "workflow.json",
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(), "size_bytes": source.stat().st_size}]
    raw = case.producer.plan(source, target=value["target"])
    semantic = raw["workflow"]["semantic"]
    expected = hashlib.sha256(b"vibecomfy.public-workflow-binding.v1\0" + _canonical(semantic)).hexdigest()
    assert value["workflow"]["semantic"]["source_semantic_sha256"] == expected
    assert {k: v for k, v in raw.items() if k not in ("workflow", "digest")} == {
        k: v for k, v in value.items() if k not in ("workflow", "digest")}
    assert "UNCLASSIFIED_OPAQUE_VALUE" not in json.dumps(value)
    assert "provider/account-1" not in json.dumps(value)
    normal = requirements.preview_envelope(value, entry=None, target=value["target"])
    assert json.loads(json.dumps(normal))["plan"] == value
    issue = {"code": "transport_regression", "severity": "error",
             "message": "Public transport witness", "details": {}}
    with pytest.raises(GenerationReadinessError) as exc:
        requirements.preview_envelope(value, entry=None, target=value["target"], issues=[issue])
    blocked = json.loads(json.dumps(exc.value.to_envelope()))
    assert blocked["plan"] == value and generation_error(blocked).to_envelope() == blocked
    assert case.producer.plan_digest(blocked["plan"]) == value["digest"]

    # Raw semantic data and newly injected credential values must refuse even
    # if someone directly constructs the blocked envelope, not be rehashed.
    assert redact_credential_data(raw) != raw
    with pytest.raises(ValueError, match="non-public plan data"):
        requirements._public_plan(raw, case.producer.plan_digest)
    with pytest.raises(ValueError, match="non-public plan data"):
        requirements.preview_envelope(raw, entry=None, target=raw["target"])
    with pytest.raises(ValueError, match="non-public plan data"):
        GenerationReadinessError({**readiness_envelope(issues=[issue]), "plan": raw})
    negative = copy.deepcopy(value)
    negative["credential"] = "fixture-only-not-a-real-credential"
    assert redact_credential_data(negative) != negative
    with pytest.raises(ValueError, match="non-public plan data"):
        requirements._public_plan(negative, case.producer.plan_digest)
    wrong = copy.deepcopy(value)
    wrong["workflow"]["semantic"]["nodes"][0]["public_inputs"][0]["value"] = 13
    with pytest.raises(ValueError, match="invalid public plan"):
        requirements._public_plan(wrong, case.producer.plan_digest)

    changed = _json(source)
    changed["1"]["inputs"]["note"] = "DIFFERENT_UNCLASSIFIED_VALUE"
    source.write_text(json.dumps(changed))
    second = _command(case, capsys, str(source), "--placement", "managed")
    assert second["status"] == "ready"
    assert second["plan"]["workflow"]["semantic"]["nodes"] == value["workflow"]["semantic"]["nodes"]
    assert second["plan"]["workflow"]["members"] != value["workflow"]["members"]
    assert second["plan"]["workflow"]["semantic"]["source_semantic_sha256"] != expected
    assert second["plan"]["digest"] != value["digest"]
    assert not requirements._same_retry_evidence(value, second["plan"], [])
    assert "DIFFERENT_UNCLASSIFIED_VALUE" not in json.dumps(second)


def test_actual_local_model_and_missing_capacity(public_case, capsys):
    case = public_case
    source = case.root / "local.api.json"
    source.write_bytes((case.files / "local.workflow.api.json").read_bytes())
    model = _json(case.files / "local.model.json")
    payload = (case.files / "local-model-only-payload.bin").read_bytes()
    assert len(payload) == model["size_bytes"] == 36
    assert hashlib.sha256(payload).hexdigest() == model["sha256"]
    dest = case.actual.models_root / model["subdir"] / model["name"]
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(payload)
    addition = f"{model['subdir']}/{model['name']}={model['url']}#{model['sha256']}"
    args = [str(source), "--placement", "managed", "--add-model", addition, "--json"]
    ready = _command(case, capsys, *args, "--dry-run")
    assert ready == _command(case, capsys, *args)
    assert ready["status"] == "ready"
    plan = ready["plan"]
    item, = plan["requirements"]
    assert item["destination"] == str(dest) and item["observed"]["size_bytes"] == 36
    assert item["observed"]["sha256"] == model["sha256"] and not plan["actions"]
    assert plan["bytes"] == {"download": 0, "known_download": 0, "unknown": [],
                             "additional_disk": 0, "capacity": None}
    target = plan["target"]
    assert target["root"] == str(case.managed) and target["python"] == str(case.python)
    assert target["models_root"] == str(case.actual.models_root)
    assert target["custom_nodes_root"] == str(case.actual.custom_nodes_root)
    assert target["recipe"]["receipt_sha256"] == case.actual.receipt_sha256
    assert not (case.root / "entries").exists()
    dest.unlink()  # deliberate test setup; preview itself never writes
    blocked = _command(case, capsys, *args)
    assert blocked["status"] == "blocked"
    value = blocked["plan"]
    assert value["bytes"]["capacity"] is None and value["bytes"]["additional_disk"] is None
    assert value["bytes"]["download"] is None
    assert {"target_capacity_unknown", "required_disk_unknown", "model_size_unknown"} <= {
        gap["code"] for gap in value["gaps"]}
    assert not dest.exists()


def test_known_model_size_supplies_required_disk(public_case, monkeypatch):
    case = public_case
    source = case.root / "known-size.json"
    source.write_text("{}")
    # Capacity is a separate selected-target fact; keep it known so the only
    # unknown left to resolve is the transfer owner's measured disk need.
    monkeypatch.setattr(requirements, "_capacity", lambda *roots: 1 << 40)
    args = cli._parser(include_requirements=True).parse_args(
        ["requirements", str(source), "--placement", "managed", "--json"])
    args.add_model = [{"name": "known.safetensors", "subdir": "checkpoints",
                       "url": "https://example.test/known.safetensors",
                       "sha256": "a" * 64, "size_bytes": 36}]
    envelope = requirements.build_preview(args)
    assert envelope["status"] == "ready" and envelope["issues"] == []
    plan = envelope["plan"]
    item, = plan["requirements"]
    assert item["action"]["kind"] == "download_model" and item["size_bytes"] == 36
    required = 2 * 36 + (1 << 30)
    assert plan["target"]["required_disk_bytes"] == required
    assert plan["bytes"] == {"download": item["size_bytes"], "known_download": item["size_bytes"],
                             "unknown": [], "additional_disk": required, "capacity": 1 << 40}
    assert plan["gaps"] == [] and plan["actions"] == [item["action"]]
    assert plan["digest"] == case.producer.plan_digest(plan) == _digest(plan)
    # The apply recompute uses the same producer and target and must reproduce it.
    again = case.producer.public_plan(source, target=plan["target"], add_models=args.add_model)
    assert again == plan


def _sam_dry_run_fixture():
    # Complete first SAM CLI JSON from paired RS1.4 run 46721471225,
    # VibeComfy job 142907736525, WS9_COMMAND_RECEIPT.
    # This is the raw --add URL@main route, not the producer's separate
    # explicitly supplied three-package recipe golden.
    expected = _json(SAM_DRY_RUN_FIXTURE)
    assert expected["plan"]["digest"] == SAM_DRY_RUN_DIGEST == _digest(expected["plan"])
    return expected


def _expected_sam_dry_run(case):
    """Bind the independent recorded JSON to this test's local fixture.

    Bind ephemeral paths, installed receipt facts and observed interpreter
    bytes from the test inputs, never from the CLI result. Recompute only
    the expected fixture digest, not the actual producer or transport digest.
    """
    expected = _sam_dry_run_fixture()
    old_root = str(Path(expected["target"]["root"]).parent)

    def bind_paths(value):
        if isinstance(value, dict):
            return {key: bind_paths(child) for key, child in value.items()}
        if isinstance(value, list):
            return [bind_paths(child) for child in value]
        if isinstance(value, str) and (value == old_root or value.startswith(old_root + "/")):
            return str(case.root) + value[len(old_root):]
        return value

    expected = bind_paths(expected)
    receipt_bytes = (case.managed / ".astrid-engine" / "install.json").read_bytes()
    receipt = json.loads(receipt_bytes)
    recipe = {
        "sha256": receipt["recipe_sha256"],
        "models_lock_sha256": receipt["models_lock_sha256"],
        "receipt_sha256": hashlib.sha256(receipt_bytes).hexdigest(),
    }
    expected["target"]["recipe"] = recipe
    expected["plan"]["target"]["recipe"] = copy.deepcopy(recipe)
    executable = case.python.resolve(strict=True)
    executable_bytes = executable.read_bytes()
    expected["plan"]["target_observed"]["python"].update(
        executable=str(executable),
        size_bytes=len(executable_bytes),
        sha256=hashlib.sha256(executable_bytes).hexdigest(),
    )
    expected["plan"]["digest"] = _digest(expected["plan"])
    return expected


def test_sam_fixture_preserves_plan_and_fix_owners_through_readiness():
    # Independent transport replay; does not claim to call the producer.
    expected = _sam_dry_run_fixture()
    plan = expected["plan"]
    source = Path(expected["fixes"][0]["instruction"]["then_argv"][3])
    args = SimpleNamespace(add=plan["inputs"]["add"], add_model=plan["inputs"]["add_models"], consent=[])
    issues, fixes = requirements._readiness(plan, args, source)
    assert issues == expected["issues"]
    assert fixes == expected["fixes"]
    assert {fix["who"] for fix in fixes} == {"agent", "human"}
    for issue in issues:
        fix_id, = issue["fix_ids"]
        fix, = [row for row in fixes if row["id"] == fix_id]
        assert fix["who"] == issue["details"]["gap"]["who"]
    with pytest.raises(GenerationReadinessError) as exc:
        requirements.preview_envelope(plan, entry=None, target=plan["target"], issues=issues, fixes=fixes)
    assert exc.value.to_envelope() == expected
    assert generation_error(expected).to_envelope() == expected


def _assert_current_sam_dry_run(first, case):
    # The historical fixture remains an independent, exact pre-WS-4 replay.
    # On the current base, only the five model-linked issues/fixes acquire
    # the advisory. Build the new expected envelope without rewriting any
    # producer gap, owner, digest, or unrelated envelope field.
    expected = _expected_sam_dry_run(case)
    assert first["plan"] == expected["plan"]
    model, = [item for item in expected["plan"]["requirements"] if item["kind"] == "model"]
    report = first["issues"][0]["details"]["reconciliation"]
    # Packaged locks may be unavailable; neither state resolves this model's
    # unknown destination. Every other report field has an exact expectation.
    assert report["locked_source_state"] in ("observed", "unavailable")
    expected_report = {
        "kind": "models", "locked_source_state": report["locked_source_state"],
        "runnable": False, "selection_required": True,
        "rows": [{
            "requirements": [model["model"]], "plan_requirement_ids": [model["id"]],
            "destination": None, "relative_destination": None, "destination_root": None,
            "sources": [], "target_observation": {"state": "unknown"}, "candidate": None,
            "runnable": False, "selection_required": True, "source_status": "unknown",
            "next_step": "Identify the exact model destination and source, then replan.",
        }],
    }
    assert report == expected_report
    linked_ids = []
    for issue, fix in zip(expected["issues"], expected["fixes"], strict=True):
        if issue["details"]["gap"]["requirement"] != model["id"]:
            continue
        if not linked_ids:
            issue["details"]["reconciliation"] = expected_report
        else:
            issue["details"]["reconciliation_ref"] = linked_ids[0]
        linked_ids.append(fix["id"])
        fix["who"] = "human"
        fix["details"] = {"selection_required": True, "runnable": False,
                          "reconciliation_ref": linked_ids[0]}
        fix["instruction"]["step"] = (
            "Identify or explicitly choose the exact model destination and source, then "
            "replan with --add-model DEST=URL#sha256 or place the exact file manually. "
            "Unknown, conflicting and unavailable observations are not proof of presence. "
            "Do not carry consent across a changed declaration.")
        # The historical read-only retry argv is still exact: same pinned
        # declaration, no apply and no carried consent.
    assert linked_ids == [f"requirements-{i}" for i in range(1, 6)]
    assert first == expected


def test_actual_sam_p56_initial_stale_and_matching_retry(public_case, capsys, monkeypatch):
    from vibecomfy.node_approvals import approval_record, consent_token

    case = public_case
    source = case.root / "sam.api.json"
    source.write_bytes((case.files / "sam.workflow.api.json").read_bytes())
    args = [str(source), "--placement", "managed", "--add", SAM_REPO + "@main", "--json", "--dry-run"]
    first = _command(case, capsys, *args)
    assert first["status"] == "blocked" and len(case.calls) == 1
    _assert_current_sam_dry_run(first, case)
    value = first["plan"]
    node, = [item for item in value["requirements"] if item["kind"] == "node"]
    assert node["source"] == {"repo": SAM_REPO, "commit": SAM_COMMIT}
    assert node["source_tree"] == _json(case.files / "sam.source-inspection.json")
    assert node["action"]["install_py"] == "never"
    record = approval_record(node["node"], placement_class="local")
    code = consent_token(record)
    assert node["approval"]["record"] == record and node["approval"]["consent_code"] == code
    assert node["approval"]["state"] == "needs_approval" and node["approval"]["runtime_grant"] == "not_observed"
    assert len([p for p in node["packages"] if p["origin"] == "requirements"]) == 9
    assert not node["recipe"]["pip_no_deps"]  # raw --add never invents the golden's extra recipe pins
    assert {"node_code_unapproved", "package_resolution_unknown", "target_capacity_unknown",
            "required_disk_unknown"} <= {gap["code"] for gap in value["gaps"]}
    fix = next(f for f in first["fixes"] if "code=" + code in f["instruction"]["then_argv"])
    assert fix["who"] == "human" and fix["scope"] == "read_only"
    assert SAM_REPO + "@" + SAM_COMMIT in fix["instruction"]["then_argv"]
    assert "files, credentials and network" in fix["instruction"]["step"]
    for invalid in ("code", "code=000000000000"):
        count = len(case.calls)
        refused = _command(case, capsys, *args, "--consent", invalid)
        assert len(case.calls) == count + 1 and refused["plan"] == value
        assert any(i["details"]["gap"]["code"] == "stale_code_consent" for i in refused["issues"])
    count = len(case.calls)
    confirmed = _command(case, capsys, *args, "--consent", "code=" + code)
    assert len(case.calls) == count + 2
    initial, retry = case.calls[-2:]
    assert initial["source"] == retry["source"] == source
    assert initial["options"]["approvals"] == [] and retry["options"]["approvals"] == [record]
    assert {k: v for k, v in initial["options"].items() if k != "approvals"} == {
        k: v for k, v in retry["options"].items() if k != "approvals"}
    assert confirmed["status"] == "blocked" and confirmed["plan"]["digest"] != value["digest"]
    approved, = [item for item in confirmed["plan"]["requirements"] if item["kind"] == "node"]
    assert approved["approval"]["record"] == record and approved["approval"]["consent_code"] == code
    assert approved["approval"]["state"] == "record_matches"
    assert approved["approval"]["runtime_grant"] == "not_observed"
    assert "package_observation_unknown" in {g["code"] for g in confirmed["plan"]["gaps"]}
    assert case.git_calls and not (case.root / "entries").exists()

    # A changed target between the two public reads is not an approval retry.
    target = requirements.selected_target("managed")
    selections = iter([target, {**target, "root": str(case.root / "different-target")}])
    monkeypatch.setattr(requirements, "selected_target", lambda _: next(selections))
    count = len(case.calls)
    refused, _ = _invoke(case.root, capsys, [*args, "--consent", "code=" + code])
    assert len(case.calls) == count + 1
    assert refused["issues"][0]["code"] == "requirements_preview_changed" and "plan" not in refused


@pytest.mark.parametrize("scenario", [
    "unallocated_runpod", "unverified_attached", "non_git_destination", "observed_checkout",
])
def test_actual_sam_protected_target_warning(public_case, capsys, monkeypatch, scenario):
    """Use recorded SAM source reads, the real public producer and actual local checkout reads."""
    from astrid.core.generation import placement
    from astrid.core.generation.backends import comfy_target
    from astrid.packs.runpod.machine import RunPodMachine
    from astrid.packs.vibecomfy import local

    case = public_case
    source = case.root / "sam.api.json"
    source.write_bytes((case.files / "sam.workflow.api.json").read_bytes())
    endpoint = "http://127.0.0.1:8188"
    selector = "runpod" if scenario == "unallocated_runpod" else endpoint
    attached = case.root / "attached"
    nodes = attached / "custom_nodes"
    python = attached / "python"
    destination = nodes / "ComfyUI-SAM-Audio"
    observed_commit = None
    known_destination = scenario in ("non_git_destination", "observed_checkout")
    if known_destination:
        destination.mkdir(parents=True)
        python.symlink_to(Path(sys.executable).resolve())
        (destination / "keep.txt").write_text("protected fixture content")
        if scenario == "observed_checkout":
            # A real, local fixture checkout of a different pin. Do not fetch
            # SAM or fabricate an observed checkout of its recorded commit.
            env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
            env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_CONFIG_SYSTEM=os.devnull, GIT_TERMINAL_PROMPT="0")

            def git(*args):
                return subprocess.run(
                    ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "commit.gpgsign=false",
                     "-c", "user.name=Preview fixture", "-c", "user.email=fixture@example.test",
                     "-C", str(destination), *args],
                    check=True, capture_output=True, text=True, env=env,
                ).stdout.strip()

            git("init", "--quiet", "--template=")
            git("remote", "add", "origin", SAM_REPO)
            git("add", "keep.txt")
            git("commit", "--quiet", "-m", "Local protected checkout fixture")
            observed_commit = git("rev-parse", "HEAD")
            assert observed_commit != SAM_COMMIT

    def forbidden(*args, **kwargs):
        pytest.fail("read-only preview attempted allocation, launch or live HTTP")

    # public_case already guards installation, alignment, Runtime launches
    # and live HTTPX traffic, and _command snapshots all protected paths.
    monkeypatch.setattr(placement, "_runpod_leases", forbidden)
    monkeypatch.setattr(RunPodMachine, "claim", forbidden)
    monkeypatch.setattr(RunPodMachine, "start", forbidden)
    monkeypatch.setattr(comfy_target, "open_comfy_http", forbidden)
    target_reads, launch_reads = [], []

    def recorded_target(self, path, payload=None, **kwargs):
        assert self.target.kind == "attached" and self.target.url == endpoint
        assert payload is None and scenario != "unallocated_runpod"
        target_reads.append(path)
        if path == "/system_stats":
            return {"system": {}} if known_destination else {}
        assert known_destination and path == "/internal/folder_paths"
        return {"custom_nodes": [str(nodes)]}

    def recorded_launch(server):
        assert known_destination and server == {"url": endpoint, "base_dir": str(attached)}
        launch_reads.append(server)
        return {"python": str(python)}

    # Only the selected attached endpoint/process evidence is recorded.
    # Agent still resolves the target, and VibeComfy observes the real local path.
    monkeypatch.setattr(comfy_target.ComfyTargetClient, "request_json", recorded_target)
    monkeypatch.setattr(local, "_observed_launch_facts", recorded_launch)
    before = snapshot(case.root)
    result = _command(case, capsys, str(source), "--placement", selector,
                      "--add", SAM_REPO + "@main", "--json", "--dry-run")
    assert snapshot(case.root) == before
    assert result["status"] == "blocked" and len(case.calls) == 1 and case.git_calls
    value = result["plan"]
    assert value == case.calls[0]["plan"] and value["digest"] == _digest(value)
    target = value["target"]
    node, = [item for item in value["requirements"] if item["kind"] == "node"]
    assert node["source"] == {"repo": SAM_REPO, "commit": SAM_COMMIT}
    assert node["source_tree"] == _json(case.files / "sam.source-inspection.json")
    assert node["packages"] and all(package["observed"] == "unknown" for package in node["packages"])
    assert node["action"]["kind"] == "manual" and node["action"]["install_py"] == "never"

    if scenario == "unallocated_runpod":
        assert target["placement_class"] == "runpod" and target["owner"] is None
        assert target["machine"] is None and not target_reads and not launch_reads
        assert "remote_apply_out_of_scope" in {gap["code"] for gap in value["gaps"]}
    else:
        assert target["placement_class"] == "attached" and target["owner"] == "human"
        assert target["endpoint"] == endpoint
        assert target_reads == (["/system_stats", "/internal/folder_paths"]
                                if known_destination else ["/system_stats"])
        assert len(launch_reads) == int(known_destination)
    observation = node["observed"]
    if not known_destination:
        assert target["root"] is None and target["python"] is None
        assert target["custom_nodes_root"] is None and node["destination"] is None
        assert value["target_observed"]["root"]["state"] == "unknown"
        assert observation["state"] == "unknown" and observation["reason"] == "destination_unknown"
        assert observation["repo"] is None and observation["commit"] is None
        assert not attached.exists()
    else:
        assert target["root"] == str(attached) and target["custom_nodes_root"] == str(nodes)
        assert value["target_observed"]["root"]["state"] == "present"
        assert node["destination"] == str(destination) and observation["state"] == "conflict"
        if scenario == "non_git_destination":
            assert observation["reason"] == "not_git_checkout"
            assert observation["repo"] is None and observation["commit"] is None
            assert not (destination / ".git").exists()
        else:
            assert observation["reason"] == "commit_mismatch"
            assert observation["repo"] == SAM_REPO and observation["commit"] == observed_commit
            assert observation["dirty"] is False
            assert (destination / ".git").is_dir()

    def warning(gap_code, issue_code):
        gap, = [row for row in value["gaps"] if row["code"] == gap_code]
        assert gap["requirement"] == node["id"] and gap["state"] == "blocked" and gap["who"] == "human"
        issue, = [row for row in result["issues"] if row["details"].get("gap") == gap]
        assert issue["code"] == issue_code and issue["severity"] == "error"
        fix, = [row for row in result["fixes"] if row["id"] in issue["fix_ids"]]
        assert fix["who"] == "human" and fix["scope"] == "read_only" and "argv" not in fix
        assert fix["instruction"]["then_argv"] == [
            "astrid", "generate", "requirements", str(source), "--placement", selector,
            "--add", SAM_REPO + "@" + SAM_COMMIT, "--json",
        ]
        step = fix["instruction"]["step"]
        # Replaces the retired Release 17 deferral text (Lead ruling #2449 7683642196).
        assert ("This preview is read-only. Only --apply with the exact digest of an approved plan "
                "changes the target, and apply refuses while this issue remains.") in step
        assert "Release 17" not in step
        return issue["message"], step

    message, step = warning("human_environment_change", "protected_change")
    if scenario == "observed_checkout":
        assert message == "A potential change affecting the observed checkout on the user-owned target is blocked."
        assert "Keep the observed checkout intact and leave any existing dependencies unchanged." in step
    else:
        assert message == "A potential change to a protected or unverified environment is blocked."
        assert "Verify the target and its ownership." in step
        assert "Leave any existing node pack and dependencies intact." in step
        assert "the user's existing environment" not in message and "Keep the existing node pack" not in step
    assert "choose a separate suitable target, then preview again" in step
    assert "This is not permission to override protection." in step
    if known_destination:
        message, step = warning("node_target_conflict", "pin_conflict")
        assert message == "The selected target has a node pack conflict."
        if scenario == "observed_checkout":
            assert "Keep the observed checkout intact." in step
        else:
            assert "Leave the conflicting destination intact." in step
            assert "Check whether it is a checkout" in step
            assert "Keep the existing checkout" not in step
        assert "choose a separate suitable target" in step
        assert "do not reuse consent after changes" in step
        assert (destination / "keep.txt").read_text() == "protected fixture content"
    assert not case.actual.custom_nodes_root.exists() and not (case.root / "entries").exists()


@pytest.mark.parametrize("bad_count", [True, -1, 1.5, "12", 2**53])
def test_actual_public_count_refusals(public_case, capsys, bad_count):
    case = public_case
    source = case.root / "counts.json"
    value = _json(case.files / "public-fields.workflow.api.json")
    value["1"]["inputs"]["max_tokens"] = bad_count
    source.write_text(json.dumps(value))
    payload, _ = _invoke(case.root, capsys, [str(source), "--placement", "managed"])
    assert payload["issues"][0]["code"] == "public_plan_invalid_count" and "plan" not in payload
    assert len(case.calls) == 1 and "plan" not in case.calls[0]


@pytest.mark.parametrize("field,value", [
    ("api_key", "fixture-only-secret"),
    ("url", "https://example.test/books/O'Reilly.bin?token=fixture-only-secret"),
    ("url", "https://name:fixture-only-secret@example.test/asset"),
])
def test_actual_credential_carriers_refuse_before_projection(public_case, capsys, field, value):
    case = public_case
    source = case.root / "credential.json"
    source.write_text(json.dumps({"1": {"class_type": "CheckpointLoaderSimple", "inputs": {field: value}}}))
    payload, capture = _invoke(case.root, capsys, [str(source), "--placement", "managed", "--json"])
    assert payload["issues"][0]["code"] == "public_plan_credentials" and "plan" not in payload
    assert "fixture-only-secret" not in capture.out + capture.err
    assert len(case.calls) == 1 and "plan" not in case.calls[0]


def test_actual_credential_repo_and_remote_refusal(public_case, capsys, monkeypatch):
    from astrid.core.generation import placement

    case = public_case
    source = case.root / "public-fields.json"
    source.write_bytes((case.files / "public-fields.workflow.api.json").read_bytes())
    payload, capture = _invoke(case.root, capsys, [
        str(source), "--placement", "managed", "--add",
        "https://name:fixture-only-secret@example.test/pack.git"])
    assert payload["issues"][0]["code"] == "public_plan_credentials" and "plan" not in payload
    assert "fixture-only-secret" not in capture.out + capture.err and not case.git_calls
    monkeypatch.setattr(placement, "_runpod_leases", lambda _: pytest.fail("preview must not query or retain paid leases"))
    remote = _command(case, capsys, str(source), "--placement", "runpod", "--json")
    assert remote["status"] == "blocked"
    assert remote["target"]["placement_class"] == "runpod" and remote["target"]["root"] is None
    assert "remote_apply_out_of_scope" in {g["code"] for g in remote["plan"]["gaps"]}


def test_attached_timeout_refuses_without_fallback(public_case, capsys, monkeypatch):
    from astrid.core.generation.backends.comfy_target import ComfyTargetClient

    case = public_case
    source = case.root / "public-fields.json"
    source.write_bytes((case.files / "public-fields.workflow.api.json").read_bytes())
    calls = []

    def timeout(self, path, **kwargs):
        calls.append(path)
        raise TimeoutError("fixture target did not answer")

    monkeypatch.setattr(ComfyTargetClient, "request_json", timeout)
    result = _command(case, capsys, str(source), "--placement", "http://127.0.0.1:8188")
    assert result["status"] == "blocked" and calls == ["/system_stats"]
    assert result["target"]["placement_class"] == "attached" and result["target"]["root"] is None
    assert any(i["details"]["gap"]["code"] == "selected_target_timeout"
               and i["details"]["state"] == "timeout" for i in result["issues"])


def test_legacy_auto_placement_read_does_not_migrate(public_case, monkeypatch):
    from astrid.core.generation import targets

    case = public_case
    path = case.root / "legacy.toml"
    path.write_text('[placement]\nkind = "local"\n')
    monkeypatch.setattr(targets, "config_path", lambda: path)
    before = snapshot(case.root)
    assert requirements.selected_target("auto")["root"] == str(case.managed)
    assert case.store.reads == ["generation"]
    assert snapshot(case.root) == before


def test_public_plan_transport_does_not_change_single_next_action(public_case):
    from astrid.core.generation.preflight import new_ladder, with_rung

    case = public_case
    source = case.root / "public-fields.json"
    source.write_bytes((case.files / "public-fields.workflow.api.json").read_bytes())
    value = case.producer.public_plan(source, target=requirements.selected_target("managed"))
    ladder = with_rung(new_ladder("compatible"), "installed", "observed", observation={"installed": True})
    ladder = with_rung(ladder, "reachable", "failed", reason="not_answering", message="Not answering")
    legacy = readiness_envelope(target={"endpoint": "http://127.0.0.1:8188"}, ladder=ladder)
    joined = readiness_envelope(target=legacy["target"], ladder=ladder, plan=value)
    assert joined["plan"] == value
    assert {k: v for k, v in joined.items() if k != "plan"} == legacy
    assert len(joined["fixes"]) == 1 and joined["next_action"] == legacy["next_action"]
    assert GenerationReadinessError(joined).to_envelope()["plan"] == value
    with pytest.raises(ValueError, match="ladder cannot opt into the strict setup contract"):
        readiness_envelope(target=legacy["target"], ladder=ladder, plan=value, attempt_count=0)


def _apply_invoke(root, capsys, args):
    """Run the public --apply path; it must never write under the test root."""
    from astrid import console

    before = snapshot(root)
    rc = console.main(["generate", "requirements", *args])
    capture = capsys.readouterr()
    assert snapshot(root) == before
    return rc, json.loads(capture.out), capture.err


@pytest.mark.parametrize("system", ["linux", "darwin", "win32"])
def test_actual_apply_refuses_without_custody_digest_or_code_consent(public_case, capsys, monkeypatch, system):
    """Replacement pins for the retired Release 17 apply deferral (Lead ruling #2449 7683642196).

    (b) without RS1.5 custody apply refuses custody_unavailable, exits
    non-zero and writes nothing; (c) a digest mismatch refuses; (d) code
    outside the catalog or baked pins refuses without --consent code. The
    macOS/Windows beta notice is shown on every outcome, never on Linux.
    """
    from vibecomfy.node_approvals import approval_record, consent_token

    from astrid.core.generation import requirements_apply, requirements_apply_io

    real_platform = requirements_apply.apply_platform
    monkeypatch.setattr(requirements_apply_io, "apply_platform", lambda system_=None: real_platform(system))
    case = public_case

    def refused(args, reason, plan):
        rc, payload, err = _apply_invoke(case.root, capsys, args)
        assert rc == 2 and payload["status"] == "refused" and payload["reason"] == reason
        assert payload["plan"] == plan and payload["published"] is False
        assert payload["platform"]["beta"] is (system != "linux")
        if system == "linux":
            assert payload["notice"] is None and err == ""
        else:
            assert requirements_apply.BETA_REPORT_URL in payload["notice"] and payload["notice"] in err
        assert not (case.root / "entries").exists()
        return payload

    # (b) and (c) on a plan with nothing to approve.
    source = case.root / "public-fields.json"
    source.write_bytes((case.files / "public-fields.workflow.api.json").read_bytes())
    base = [str(source), "--placement", "managed"]
    ready = _command(case, capsys, *base, "--json")
    assert ready["status"] == "ready"
    plan = ready["plan"]
    custody = refused([*base, "--apply", plan["digest"]], "custody_unavailable", plan)
    assert custody["approved_digest"] == plan["digest"]
    refused([*base, "--apply", "0" * 64], "plan_changed", None)

    # (d) SAM is outside the catalog and baked pins: no flag, user_env or a
    # stale code is refused; the exact code reaches only the custody refusal.
    sam = case.root / "sam.api.json"
    sam.write_bytes((case.files / "sam.workflow.api.json").read_bytes())
    base = [str(sam), "--placement", "managed", "--add", SAM_REPO + "@main"]
    first = _command(case, capsys, *base, "--json")
    node, = [item for item in first["plan"]["requirements"] if item["kind"] == "node"]
    assert node["approval"]["state"] == "needs_approval"
    code = "code=" + consent_token(approval_record(node["node"], placement_class="local"))
    unapproved = first["plan"]
    refused([*base, "--apply", unapproved["digest"]], "not_authorized", unapproved)
    refused([*base, "--apply", unapproved["digest"], "--consent", "user_env"], "not_authorized", unapproved)
    refused([*base, "--apply", unapproved["digest"], "--consent", "code=000000000000"],
            "needs_code_consent", unapproved)
    confirmed = _command(case, capsys, *base, "--consent", code, "--json")["plan"]
    assert confirmed["digest"] != unapproved["digest"]
    refused([*base, "--apply", unapproved["digest"], "--consent", code], "plan_changed", None)
    refused([*base, "--apply", confirmed["digest"], "--consent", code], "custody_unavailable", confirmed)


def test_retry_retains_ambiguous_source_declarations():
    # A read-only recovery command must not hide a conflicting requested ref.
    raw = [SAM_REPO + "@main", SAM_REPO + "@" + "a" * 40]
    args = SimpleNamespace(add=raw, add_model=[], consent=[])
    plan = {"target": {"placement_class": "local"}, "requirements": [
        {"kind": "node", "node": {"repo": SAM_REPO, "commit": SAM_COMMIT},
         "approval": {"record": {"approval_sha256": "fixture"}}}]}
    retry = requirements._retry_argv(args, Path("workflow.json"), plan, consent_valid=True)
    assert [retry[i + 1] for i, part in enumerate(retry) if part == "--add"] == raw
    assert "--apply" not in retry

"""WS-4 real requirements CLI, actual pinned producer, recorded read-only I/O.

The SAM graph and exact-tree receipt are the existing WS-9 recorded fixtures.
Other registry responses/pack trees are synthetic offline discriminators, not
claims about a live registry. No producer result is substituted.
"""
from __future__ import annotations

import builtins
import copy
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from urllib import request as urllib_request

import httpx
import pytest

from tests.core.generation.test_requirements_preview import (
    SAM_COMMIT, SAM_REPO, _command, _invoke, _json, public_case,
)

SAM_CLASSES = ["SAMAudioPipelineLoader", "SAMAudioTextSeparator"]
OTHER_CLASS = "OtherPackLoader"
OTHER_REPO = "https://github.com/example/other-pack.git"
OTHER_COMMIT = "b" * 40
ATTACHED = "http://127.0.0.1:18888"


def forbidden(*args, **kwargs):
    pytest.fail("WS-4 preview attempted live I/O, execution, or a protected write")


def _pack(slug, repo, commit):
    return {"id": slug, "name": slug, "repository": repo,
            "latest_version": "1.2.3", "commit": commit}


class RecordingRegistry:
    def __init__(self, resolver):
        self.resolver = resolver
        self.calls = []
        self.invocations = []
        self.exact = {}
        self.search = {}
        self.schema = {}
        self.manager_failure = None
        self.cache_failure = False
        self.clock_step = 0
        self.clock = None

    def get(self, url, **kwargs):
        request = httpx.Request("GET", url, params=kwargs.get("params"),
                                headers=kwargs.get("headers"))
        timeout = kwargs["timeout"]
        assert 0 < timeout <= 5
        self.calls.append((request.url.host, request.url.path, dict(request.url.params), timeout))
        if self.clock is not None:
            self.clock[0] += self.clock_step
        base = str(request.url).split("?", 1)[0]
        if base in {self.resolver.MANAGER_NODE_MAP_URL, self.resolver.MANAGER_EXTENSION_MAP_URL,
                    self.resolver.MANAGER_NODE_LIST_URL}:
            result = self.manager_failure or (
                200, [] if base == self.resolver.MANAGER_NODE_LIST_URL else {})
        elif request.url.host == "api.comfy.org" and request.url.path.startswith("/comfy-nodes/"):
            result = self.exact.get(request.url.path.split("/")[2], (404, {}))
        elif request.url.host == "api.comfy.org" and request.url.path == "/nodes/search":
            assert set(request.url.params) == {"search"}
            result = self.search.get(request.url.params["search"], (200, {"nodes": []}))
        elif request.url.host == "api.comfy.org" and request.url.path.endswith("/versions"):
            result = (200, [{"version": "1.2.3"}])
        elif request.url.host == "api.comfy.org" and request.url.path.endswith("/schema"):
            result = self.schema.get(request.url.path.split("/")[2], (200, {"nodes": {}}))
        else:
            pytest.fail(f"unexpected registry request: {request.url}")
        if isinstance(result, type) and issubclass(result, httpx.RequestError):
            raise result("recorded transport failure", request=request)
        status, body = result
        return httpx.Response(status, json=body, request=request)


@pytest.fixture
def ws4(public_case, monkeypatch, capsys):
    from astrid.core.generation import asset_alignment, asset_gaps, engine_runner
    from astrid.core.generation.backends.comfy_target import ComfyTargetClient
    from vibecomfy import entries, fetch
    from vibecomfy.node_packs import _install
    from vibecomfy.registry import pack_resolver
    from vibecomfy.requirements import _sources

    case = public_case
    replay = RecordingRegistry(pack_resolver)
    selected_reads = []
    state = SimpleNamespace(info={"LoadAudio": {}, "SaveAudio": {}}, timeout=False)
    real_resolve = pack_resolver.resolve_missing_nodes

    class NoGithub:
        get = staticmethod(forbidden)

    def resolve(records, **kwargs):
        # Only inject clients (and a simulated monotonic clock for expiry).
        # The real grouped resolver runs against Agent's actual inputs/cache/deadline.
        assert isinstance(records, list)
        cache = kwargs["cache_root"]
        assert not cache.is_relative_to(case.root)
        assert cache.is_dir()
        now = time.monotonic()
        assert 0 < kwargs["deadline"] - now <= 30
        replay.invocations.append(copy.deepcopy(records))
        with monkeypatch.context() as patch:
            if replay.cache_failure:
                def cache_failure(*args, **kw):
                    raise OSError("recorded cache write failure")
                patch.setattr(pack_resolver, "_atomic_write_json", cache_failure)
            replay.clock = [now] if replay.clock_step else None
            if replay.clock is not None:
                patch.setattr(pack_resolver.time, "monotonic", lambda: replay.clock[0])
            try:
                return real_resolve(records, registry_client=replay, manager_client=replay,
                                    github_client=NoGithub(), **kwargs)
            finally:
                replay.clock = None

    monkeypatch.setattr(pack_resolver, "resolve_missing_nodes", resolve)

    def request_json(self, path, payload=None, **kwargs):
        assert payload is None  # all selected-target requests must be GETs
        assert self.target.url in (case.actual.url, ATTACHED)
        selected_reads.append((self.target.url, path))
        if path == "/object_info":
            assert 0 < kwargs["timeout"] <= 2
            if state.timeout:
                raise TimeoutError("recorded selected-target timeout")
            return copy.deepcopy(state.info)
        assert self.target.url == ATTACHED
        if path == "/system_stats":
            return {"system": {}}
        if path == "/internal/folder_paths":
            # Split roots are deliberately ambiguous: no guessed models_root.
            return {"custom_nodes": [str(case.root / "one/custom_nodes"),
                                     str(case.root / "two/custom_nodes")],
                    "checkpoints": [str(case.root / "one/models/checkpoints"),
                                    str(case.root / "two/models/checkpoints")]}
        pytest.fail(f"unexpected selected-target request: {path}")

    monkeypatch.setattr(ComfyTargetClient, "request_json", request_json)

    for name in ("install_pack", "restore_pack", "install_required_packs",
                 "_install_pack_via_clone", "_checkout_ref_and_verify", "_install_pack_pip_packages"):
        monkeypatch.setattr(_install, name, forbidden)
    for name in ("download", "download_many", "_download_stream"):
        monkeypatch.setattr(fetch, name, forbidden)
    monkeypatch.setattr(entries, "import_as_entry", forbidden)
    monkeypatch.setattr(asset_alignment, "align", forbidden)
    monkeypatch.setattr(asset_gaps, "apply_attached_model_download", forbidden)
    monkeypatch.setattr(engine_runner, "install_engine", forbidden)
    monkeypatch.setattr(urllib_request, "urlopen", forbidden)
    monkeypatch.setattr(os, "system", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(subprocess, "check_call", forbidden)
    monkeypatch.setattr(subprocess, "check_output", forbidden)

    def recorded_git(argv, **kwargs):
        assert argv == [
            "git", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
            "ls-remote", "--exit-code", "--", SAM_REPO,
            "refs/heads/main", "refs/tags/main", "refs/tags/main^{}",
        ]
        assert kwargs["check"] is True and kwargs["timeout"] == 30
        case.git_calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, (case.files / "sam.ref.txt").read_text(), "")

    monkeypatch.setattr(subprocess, "run", recorded_git)
    inspections = []

    def inspect_source(repo, commit, **kwargs):
        inspections.append((repo, commit))
        if (repo, commit) == (SAM_REPO, SAM_COMMIT):
            return _json(case.files / "sam.source-inspection.json")
        assert (repo, commit) == (OTHER_REPO, OTHER_COMMIT)
        return {"repo": repo, "commit": commit, "tree": "c" * 40,
                "class_names": [OTHER_CLASS],
                "class_files": [{"classes": [OTHER_CLASS], "git_blob": "d" * 40, "path": "nodes.py"}],
                "incomplete_class_files": [], "checkout_bytes": 17,
                "constraints": [], "packages": [], "pyproject_packages": [], "files": [],
                "dynamic_dependencies": False, "submodules": [],
                "recipe": {"requirements_txt": None, "pip_no_deps": []},
                "install_py": {"present": False, "run": False}}

    monkeypatch.setattr(_sources, "inspect_source", inspect_source)
    # The existing public_case fixture guards launcher opens, live httpx and
    # state writes. Snapshot the entire case root, including these negative
    # custody witnesses, at every real console invocation.
    marker_dir = case.root / "entries" / "must-not-touch"
    marker_dir.mkdir(parents=True)
    for name in ("entry.json", "approval.json", "source.json", "config.json", "lock.json"):
        (marker_dir / name).write_text(name, encoding="utf-8")

    def invoke(*args, admitted=True):
        real_open, real_path_open, real_os_open = builtins.open, Path.open, os.open

        def protect(path, dir_fd=None):
            if not isinstance(path, (str, bytes, os.PathLike)):
                return
            candidate = Path(os.fsdecode(path))
            if dir_fd is not None and not candidate.is_absolute():
                candidate = Path(os.readlink(f"/proc/self/fd/{dir_fd}")) / candidate
            if candidate.resolve().is_relative_to(case.root):
                forbidden(path)

        def open_file(path, mode="r", *a, **kw):
            if any(flag in mode for flag in "wax+"):
                protect(path)
            return real_open(path, mode, *a, **kw)

        def open_path(path, mode="r", *a, **kw):
            if any(flag in mode for flag in "wax+"):
                protect(path)
            return real_path_open(path, mode, *a, **kw)

        def os_open(path, flags, *a, **kw):
            if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
                protect(path, kw.get("dir_fd"))
            return real_os_open(path, flags, *a, **kw)

        with monkeypatch.context() as patch:
            patch.setattr(builtins, "open", open_file)
            patch.setattr(Path, "open", open_path)
            patch.setattr(os, "open", os_open)
            for name in ("mkdir", "unlink", "remove", "rmdir", "chmod", "utime"):
                original = getattr(os, name)

                def guarded_os(path, *a, _original=original, **kw):
                    protect(path, kw.get("dir_fd"))
                    return _original(path, *a, **kw)

                patch.setattr(os, name, guarded_os)
            for name in ("rename", "replace"):
                original = getattr(os, name)

                def guarded_move(source, destination, *a, _original=original, **kw):
                    protect(source, kw.get("src_dir_fd"))
                    protect(destination, kw.get("dst_dir_fd"))
                    return _original(source, destination, *a, **kw)

                patch.setattr(os, name, guarded_move)
            for name in ("mkdir", "unlink", "rmdir", "rename", "replace"):
                original = getattr(Path, name)

                def guarded(path, *a, _original=original, _name=name, **kw):
                    protect(path)
                    if _name in ("rename", "replace") and a:
                        protect(a[0])
                    return _original(path, *a, **kw)

                patch.setattr(Path, name, guarded)
            if admitted:
                return _command(case, capsys, *args)
            return _invoke(case.root, capsys, list(args))[0]

    return SimpleNamespace(case=case, replay=replay, state=state, invoke=invoke,
                           selected_reads=selected_reads, inspections=inspections)


def _sam(ws4, *, repeat=False, other=False, model=False):
    raw = _json(ws4.case.files / "sam.workflow.api.json")
    if repeat:
        raw["6"] = copy.deepcopy(raw["1"])
    if other:
        raw["7"] = {"class_type": OTHER_CLASS, "inputs": {}}
    if model:
        raw["8"] = {"class_type": "CheckpointLoaderSimple",
                    "inputs": {"ckpt_name": "ws4-missing.safetensors"}}
    path = ws4.case.root / "sam.api.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


def _report(payload, kind):
    reports = [issue["details"]["reconciliation"] for issue in payload["issues"]
               if issue["details"].get("reconciliation", {}).get("kind") == kind]
    report, = reports
    assert report["selection_required"] and report["runnable"] is False
    return report


def _registry(payload):
    report = _report(payload, "node_packs")
    assert report["registry"]["state"] == "searched"
    return report["registry"]["result"]


def _gap_classes(payload):
    return {gap["requirement"] for gap in payload["plan"]["gaps"]
            if gap["code"] == "node_class_unresolved"}


def _reconciliation_fixes(payload):
    return [fix for fix in payload["fixes"] if fix["details"].get("selection_required")]


def _assert_advisory(payload):
    assert payload["status"] == "blocked"
    assert payload["plan"]["inputs"]["approvals"] == []
    for fix in _reconciliation_fixes(payload):
        argv = fix["instruction"]["then_argv"]
        assert fix["who"] == "human" and fix["scope"] == "read_only"
        assert not fix["details"]["runnable"]
        assert argv[:3] == ["astrid", "generate", "requirements"]
        assert "--apply" not in argv and "--consent" not in argv


def test_sam_name_only_candidates_never_install(ws4, monkeypatch):
    from vibecomfy import node_approvals

    path = _sam(ws4, repeat=True)
    options = [_pack("sam-audio", f"https://github.com/{owner}/sam-audio", commit)
               for owner, commit in (("one", "a" * 40), ("two", "b" * 40))]
    ws4.replay.search["SAM Audio"] = (200, {"nodes": options})
    with monkeypatch.context() as patch:
        patch.setattr(node_approvals, "approval_record", forbidden)
        patch.setattr(node_approvals, "consent_token", forbidden)
        payload = ws4.invoke(str(path), "--placement", "managed", "--json")
    _assert_advisory(payload)
    assert _gap_classes(payload) == set(SAM_CLASSES)
    result = _registry(payload)
    group, = result["groups"]
    assert group["group"] == "SAM Audio" and group["classes"] == SAM_CLASSES
    assert group["state"] == "partial" and group["classes_without_exact_evidence"] == SAM_CLASSES
    assert len(group["candidates"]) == 2
    for candidate in group["candidates"]:
        assert candidate["selection_required"] and not candidate["runnable"]
        assert candidate["class_evidence"] == {name: ["name_only"] for name in SAM_CLASSES}
        assert candidate["pin_state"] == "conflicting"
        assert "command" not in candidate and "approval" not in candidate
    assert {candidate["sources"][0]["pack"]["url"] for candidate in group["candidates"]} == {
        option["repository"] for option in options}
    assert not [item for item in payload["plan"]["requirements"] if item["kind"] == "node"]
    assert all("--add" not in fix["instruction"]["then_argv"] for fix in _reconciliation_fixes(payload))
    assert ws4.inspections == [] and ws4.case.git_calls == []
    assert ws4.selected_reads == [(ws4.case.actual.url, "/object_info")]
    assert len(ws4.replay.invocations) == 1
    assert {row["class_type"] for row in ws4.replay.invocations[0]} == set(SAM_CLASSES)
    # Untrusted evidence must not broaden the public credential boundary.
    sentinel = "fixture-only-registry-secret"
    ws4.replay.search["SAM Audio"] = (200, {"nodes": [
        _pack("sam-audio", f"https://fixture:{sentinel}@github.com/example/unsafe", "a" * 40)]})
    refused_evidence = ws4.invoke(str(path), "--placement", "managed")
    _assert_advisory(refused_evidence)
    assert sentinel not in json.dumps(refused_evidence)
    assert not [item for item in refused_evidence["plan"]["requirements"] if item["kind"] == "node"]
    assert ws4.inspections == [] and ws4.case.git_calls == []


def test_grouped_queries_and_unavailable_are_bounded(ws4, monkeypatch):
    path = _sam(ws4, repeat=True)
    args = [str(path), "--placement", "managed", "--json"]
    empty = ws4.invoke(*args)
    result = _registry(empty)
    group, = result["groups"]
    assert group["state"] == "no_match" and group["candidates"] == []
    assert result["logical_queries"] == 3 and result["http_requests"] == len(ws4.replay.calls) == 5
    assert [row[1] for row in ws4.replay.calls if row[0] == "api.comfy.org"] == [
        f"/comfy-nodes/{name}/node" for name in SAM_CLASSES] + ["/nodes/search"]
    assert all(row["source_tier_status"]["github"] == "skipped" for row in group["lookups"])
    assert empty == ws4.invoke(*args)  # fresh scratch, stable recorded result and digest
    # A default tempfile probe inside the selected installation is a write,
    # even if it is deleted immediately. Reject that parent before creation.
    with monkeypatch.context() as patch:
        for name in ("TMPDIR", "TEMP", "TMP"):
            patch.setenv(name, str(ws4.case.actual.root))
        patch.setattr(tempfile, "tempdir", None)
        assert _registry(ws4.invoke(*args)) == result

    options = [_pack(f"candidate-{i}", f"https://github.com/example/candidate-{i}", "a" * 40)
               for i in range(6)]
    ws4.replay.search["SAM Audio"] = (200, {"nodes": options})
    capped = _registry(ws4.invoke(*args))["groups"][0]
    assert capped["candidate_limit_reached"] and len(capped["candidates"]) == 3
    assert capped["state"] == "partial"
    ws4.replay.search.clear()

    # A real selected endpoint that advertises both classes does not authorize
    # their source; it also must not cause another external pack search.
    ws4.state.info.update({name: {} for name in SAM_CLASSES})
    before = len(ws4.replay.calls)
    advertised = ws4.invoke(*args)
    report = _report(advertised, "node_packs")
    assert report["registry"]["state"] == "not_searched"
    assert all(row["state"] == "advertised" for row in report["inventory"]["classes"])
    assert len(ws4.replay.calls) == before
    _assert_advisory(advertised)
    ws4.state.info = {"LoadAudio": {}, "SaveAudio": {}}

    ref = _pack("sam-audio", SAM_REPO, "a" * 7)
    ws4.replay.exact[SAM_CLASSES[0]] = (200, {"node": ref})
    ws4.replay.search["SAM Audio"] = (200, {"nodes": [ref]})
    ws4.replay.schema["sam-audio"] = (200, {"nodes": {SAM_CLASSES[0]: {"input": {}}}})
    exact = _registry(ws4.invoke(*args))["groups"][0]["candidates"][0]
    assert exact["class_evidence"][SAM_CLASSES[0]] == ["registry_exact_class", "registry_schema"]
    assert exact["class_evidence"][SAM_CLASSES[1]] == ["name_only"]
    assert exact["pin_state"] == "needs_exact_pin" and exact["selection_required"]

    ws4.replay.manager_failure = httpx.ReadTimeout
    ws4.state.timeout = True
    for failure in ((401, {}), (403, {}), httpx.ReadTimeout):
        ws4.replay.schema["sam-audio"] = failure
        degraded = ws4.invoke(*args)
        result = _registry(degraded)
        group, = result["groups"]
        assert group["state"] == "partial" and group["unresolved_classes"] == SAM_CLASSES
        assert group["lookups"][0]["source_tier_status"]["comfy-registry"] == "degraded"
        assert group["lookups"][0]["source_tier_status"]["comfyui-manager"] == "unavailable"
        assert group["candidates"][0]["class_evidence"][SAM_CLASSES[0]] == ["registry_exact_class"]
        assert _report(degraded, "node_packs")["inventory"]["state"] == "timeout"
        _assert_advisory(degraded)
    ws4.replay.cache_failure = True
    ws4.replay.schema["sam-audio"] = (200, {"nodes": {}})
    assert _registry(ws4.invoke(*args))["groups"][0]["state"] == "partial"

    ws4.replay.clock_step = 15
    before = len(ws4.replay.calls)
    limited = _registry(ws4.invoke(*args))
    assert limited["http_requests"] == len(ws4.replay.calls) - before <= 3
    assert limited["unresolved_classes"] == SAM_CLASSES
    assert limited["groups"][0]["state"] == "partial"
    assert all(0 < call[3] <= 5 for call in ws4.replay.calls)
    raw = {str(i + 1): {"class_type": f"Unknown{i:02d}Loader", "inputs": {}} for i in range(40)}
    overflow = ws4.case.root / "overflow.json"
    overflow.write_text(json.dumps(raw))
    result = _registry(ws4.invoke(str(overflow), "--placement", "managed"))
    assert result["class_limit_overflow"] == [f"Unknown{i:02d}Loader" for i in range(32, 40)]
    assert result["limits"] == {"classes": 32, "candidates_per_group": 3, "http_requests": 128}


def test_multiple_pack_choices_require_explicit_pinned_add(ws4):
    path = _sam(ws4, other=True, model=True)
    sam_ref = _pack("sam-audio", SAM_REPO, SAM_COMMIT)
    other_ref = _pack("other-pack", OTHER_REPO, OTHER_COMMIT)
    ws4.replay.search = {"SAM Audio": (200, {"nodes": [sam_ref]}),
                        "Other Pack": (200, {"nodes": [other_ref]})}
    args = [str(path), "--placement", "managed", "--json"]
    unchosen = ws4.invoke(*args)
    _assert_advisory(unchosen)
    assert _gap_classes(unchosen) == {*SAM_CLASSES, OTHER_CLASS}
    assert len(_registry(unchosen)["groups"]) == 2
    assert _report(unchosen, "models")["rows"]
    assert ws4.inspections == [] and ws4.case.git_calls == []
    # Explicit human selection is the only path to a source inspection.
    first = ws4.invoke(*args, "--add", SAM_REPO + "@main")
    _assert_advisory(first)
    assert _gap_classes(first) == {OTHER_CLASS}
    assert len(ws4.case.git_calls) == 1
    assert ws4.inspections == [(SAM_REPO, SAM_COMMIT)]
    assert all(SAM_REPO + "@" + SAM_COMMIT in fix["instruction"]["then_argv"]
               for fix in _reconciliation_fixes(first))
    assert first["plan"]["digest"] != unchosen["plan"]["digest"]

    exact_args = [*args, "--add", SAM_REPO + "@" + SAM_COMMIT]
    pinned = ws4.invoke(*exact_args, "--add", OTHER_REPO + "@" + OTHER_COMMIT)
    _assert_advisory(pinned)
    assert _gap_classes(pinned) == set()
    nodes = [item for item in pinned["plan"]["requirements"] if item["kind"] == "node"]
    assert {(item["source"]["repo"], item["source"]["commit"]) for item in nodes} == {
        (SAM_REPO, SAM_COMMIT), (OTHER_REPO, OTHER_COMMIT)}
    assert all(item["approval"]["state"] == "needs_approval"
               and item["approval"]["runtime_grant"] == "not_observed"
               and item["action"]["install_py"] == "never" for item in nodes)
    assert len(ws4.case.git_calls) == 1
    assert pinned["plan"]["digest"] != first["plan"]["digest"]
    assert ws4.replay.invocations[-1] == [{"class_type": OTHER_CLASS}]
    # Explicitly drop the prior declaration by omitting it in a fresh preview;
    # there is no new flag, implicit add, or consent carryover.
    dropped = ws4.invoke(*exact_args)
    assert _gap_classes(dropped) == {OTHER_CLASS}
    assert dropped["plan"]["digest"] != pinned["plan"]["digest"]
    assert dropped["plan"]["inputs"]["approvals"] == []
    assert not any(item["kind"] == "node" and item["source"]["repo"] == OTHER_REPO
                   for item in dropped["plan"]["requirements"])
    calls = len(ws4.case.calls)
    invocations, inspections = len(ws4.replay.invocations), len(ws4.inspections)
    # WS-3 enrollment refuses an unapproved plan with exit 2, the exact
    # unapproved plan echoed back, and nothing published.
    refused = ws4.invoke(*exact_args, "--apply", dropped["plan"]["digest"], admitted=False)
    assert refused["status"] == "refused" and refused["reason"] == "not_authorized"
    assert refused["next_step"] == ("Nothing further was written. Preview the plan again and "
                                    "approve its current digest; effects listed as done remain "
                                    "on the target.")
    assert refused["plan"] == dropped["plan"]
    assert refused["approved_digest"] == dropped["plan"]["digest"]
    assert refused["published"] is False
    # One read-only admission re-plan of the same declaration, then nothing:
    # no new registry lookup, git call or unapproved source read, and no write.
    assert len(ws4.case.calls) == calls + 1
    assert ws4.case.calls[-1]["plan"] == dropped["plan"]
    assert len(ws4.replay.invocations) == invocations
    assert len(ws4.case.git_calls) == 1
    assert ws4.inspections[inspections:] == [(SAM_REPO, SAM_COMMIT)]


def test_model_candidates_keep_exact_destination_and_no_writes(ws4):
    case = ws4.case
    source = case.root / "local.api.json"
    source.write_bytes((case.files / "local.workflow.api.json").read_bytes())
    model = _json(case.files / "local.model.json")
    payload = (case.files / "local-model-only-payload.bin").read_bytes()
    name = model["name"]
    correct = case.actual.models_root / model["subdir"] / name
    wrong = case.actual.models_root / "loras" / name
    wrong.parent.mkdir(parents=True, exist_ok=True)
    wrong.write_bytes(payload)
    args = [str(source), "--placement", "managed", "--json"]
    wrong_add = f"loras/{name}={model['url']}#{model['sha256']}"
    missing = ws4.invoke(*args, "--add-model", wrong_add)
    _assert_advisory(missing)
    rows = _report(missing, "models")["rows"]
    row, = [row for row in rows if row["destination"] == str(correct)]
    assert row["relative_destination"] == f"{model['subdir']}/{name}"
    assert row["target_observation"]["state"] == "missing" and row["candidate"] is None
    assert row["sources"] == [] and row["source_status"] == "unknown"
    decoy, = [row for row in rows if row["destination"] == str(wrong)]
    assert decoy["target_observation"]["state"] == "present"
    assert decoy["candidate"]["destination"] == str(wrong) and not decoy["candidate"]["runnable"]
    assert not correct.exists()

    exact_add = f"{model['subdir']}/{name}={model['url']}#{model['sha256']}"
    chosen = ws4.invoke(*args, "--add-model", exact_add)
    row, = _report(chosen, "models")["rows"]
    assert row["destination"] == str(correct) and row["candidate"] is None
    assert row["source_status"] == "incomplete" and row["target_observation"]["state"] == "missing"
    assert row["sources"][0]["url"] == model["url"] and row["sources"][0]["sha256"] == model["sha256"]
    assert chosen["plan"]["digest"] != missing["plan"]["digest"] and not correct.exists()

    # Deliberate setup only: the exact bytes now exist, while another declared
    # loader is still missing, so the real blocked envelope carries both rows.
    correct.parent.mkdir(parents=True, exist_ok=True)
    correct.write_bytes(payload)
    raw = _json(source)
    raw["2"] = {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "other.safetensors"}}
    source.write_text(json.dumps(raw))
    observed = ws4.invoke(*args, "--add-model", exact_add)
    _assert_advisory(observed)
    rows = _report(observed, "models")["rows"]
    row, = [row for row in rows if row["destination"] == str(correct)]
    assert row["candidate"] == {"destination": str(correct), "sha256": model["sha256"],
                                "size_bytes": len(payload), "identity": "observed_bytes",
                                "runnable": False, "selection_required": True}
    assert row["target_observation"]["state"] == "present"
    assert row["target_observation"]["sha256"] == model["sha256"]
    assert all(other["candidate"] is None for other in rows if other is not row)
    # Same-machine attached selection with split folders cannot invent a root.
    attached = ws4.invoke(str(source), "--placement", ATTACHED, "--add-model", exact_add)
    _assert_advisory(attached)
    assert attached["target"]["models_root"] is None and attached["target"]["placement_class"] == "attached"
    assert all(row["destination"] is None and row["candidate"] is None
               and row["target_observation"]["state"] == "unknown"
               for row in _report(attached, "models")["rows"])
    assert ws4.replay.invocations == [] and ws4.inspections == [] and ws4.case.git_calls == []

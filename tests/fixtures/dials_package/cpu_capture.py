"""116-U6 diagnostic driver; do not dispatch before exact venue approval.

One isolated CPU schema + admission/refusal diagnostic. No actual CC-14
measurement is authorized or possible for the current executable Dials
manifests. This script deliberately has no measure() call or substitute
adapter. The only server accommodation is an unserved real RouteTableDef
for the upstream import-time registrations; no request is handled.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import importlib.metadata
import inspect
import json
import os
import re
import runpy
import subprocess
import sys
import traceback
from pathlib import Path
from types import SimpleNamespace

AGENT = "cebc8cfe7d3b64f627eceba50ef9815d0f5e1bd2"
U6 = "2327291744b09a25bfd57881437f657e04b81dbf"
POMS = "b1e485f55e47db6f83ca950d83836eec8ec53170"
COMFY = "6bfaacc67c2103481e5f0c84d75257cd0581d86a"
RUNTIME = "6edc705decbd5218ac9bb4278d7655e6e7f67537"
NODE = "a0a8a8f6ebe3f2b78904a6a106501f1bfdcb3a0c"
NODE_REPO = "https://github.com/matlowai/ComfyUI-Dials.git"
SLUG = "ComfyUI-Dials"
FIXTURE = Path("tests/fixtures/dials_package")
SCRIPT = FIXTURE / "cpu_capture.py"
POINT = Path("astrid/packs/h3_av/extensions/points/provider.yaml")
ALL_CLASSES = {
    "DialsMakeDial", "DialsApplyDial", "DialsLoadDial", "DialsCombineDials",
    "DialsSaveDial", "MAIDialRack", "MAIDialHoldMap", "MAIDialMake",
    "MAIDialMakeFromPictures", "MAIDialMakeFromVideos", "MAIDialCombine",
}
EXPOSED = {"MAIDialRack", "MAIDialMake", "MAIDialMakeFromPictures", "MAIDialMakeFromVideos"}
NODE_BLOBS = {
    "__init__.py": "19fd4ea8c3824b15c3e95c025b6c4805da016286",
    "ownership.py": "7e5c7ca3e28a2b4c1fef40c5ae32ff4d27d6f02e",
    "nodes.py": "a4e895f1292d69a08f74ed5fd662d49a037d2603",
    "dials/__init__.py": "ea95b30565ce43426e33a31824d20873da18c880",
    "dials/analysis.py": "0e3f91259a0d1592929cab3a18160edf3c1be0be",
    "dials/blocks.py": "9b44d415bffa17eaea4ac2236487de370b2f033d",
    "dials/core.py": "0e746aed255482d5d66834c326b72608288bf941",
    "dials/editor.py": "782c75f151bad232c92445ab836ad4b4fc621dd5",
    "dials/envelopes.py": "ad087f8590040dd18d8117f2bc6ce722085fc7bf",
    "dials/nodes.py": "21becf7c3dd44b313928d70ba10df0b3023b6309",
    "dials/presets.py": "7aa94b17cb99747142702cc8fb9f330750e954ee",
    "dials/routes.py": "c5e3c7271f6dcfca6e70a13a28f667aa177e2a1e",
    "dials/timecurve.py": "a0000bb5b727fff1d9262769e78a8e2aa6b9104c",
    "pyproject.toml": "ce4b62ec751025f93528eeca205884c16fbe29bf",
    "LICENSE": "0ad25db4bd1d86c452db3f9602ccdbe172438f52",
}
PRE_LIMIT = 1_800_000_000
FINAL_LIMIT = 2_000_000_000


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], stderr=subprocess.PIPE)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def git_blob(data):
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()


def write_json(path, value):
    # Encode first: a serialization failure must not create a truncated success file.
    data = (json.dumps(value, indent=2, allow_nan=False) + "\n").encode()
    require(path.parent.is_dir() and not path.parent.is_symlink(), "unsafe output parent")
    with path.open("xb") as stream:
        stream.write(data)


def verify_checkout(root, commit):
    require(git(root, "rev-parse", "HEAD").decode().strip() == commit,
            f"wrong checkout: {root.name}")
    require(not git(root, "status", "--porcelain", "--untracked-files=no").strip(),
            f"tracked source changed: {root.name}")
    return {"commit": commit, "tree": git(root, "rev-parse", "HEAD^{tree}").decode().strip()}


def disk_bytes(root):
    return int(subprocess.check_output(["du", "-sb", str(root)]).split()[0])


def failure(exc):
    info = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()}
    if isinstance(exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        if isinstance(exc, subprocess.CalledProcessError):
            info["returncode"] = exc.returncode
        else:
            info["timeout"] = exc.timeout
        for key in ("stdout", "stderr"):
            value = getattr(exc, key, None)
            if value is not None:
                value = value.encode() if isinstance(value, str) else value
                info[key + "_base64"] = base64.b64encode(value).decode()
    return info


def stage(ledger, key, fn):
    try:
        value = fn()
    except (Exception, KeyboardInterrupt) as exc:
        ledger[key] = {"status": "error", "exception": failure(exc)}
        return None
    ledger[key] = {"status": "success"}
    return value


def verify_node_source(node):
    # Walk only materialized source, not .git's promisor object database.
    # Reject extra untracked modules, tensors and media as well as symlinks.
    actual = set()
    for directory, subdirs, files in os.walk(node, followlinks=False):
        if Path(directory) == node and ".git" in subdirs:
            subdirs.remove(".git")
        for name in subdirs + files:
            require(not (Path(directory) / name).is_symlink(), "unexpected source symlink")
        for name in files:
            path = Path(directory) / name
            require(path.is_file(), "unexpected nonregular source")
            actual.add(path.relative_to(node).as_posix())
    require(actual == set(NODE_BLOBS), "sparse source file set differs from approved set")
    for relative, expected in NODE_BLOBS.items():
        require(git_blob((node / relative).read_bytes()) == expected,
                f"source blob mismatch: {relative}")


def preflight(root, script_commit, script_sha, identity):
    require(re.fullmatch(r"[0-9a-f]{40}", script_commit), "need approved immutable script commit")
    require(re.fullmatch(r"[0-9a-f]{64}", script_sha), "need approved script SHA256")
    require(os.environ.get("CUDA_VISIBLE_DEVICES") == "", "CPU-only environment required")
    for key in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE"):
        require(os.environ.get(key) == "1", f"missing offline/isolation setting {key}")
    for key in ("HOME", "TMPDIR", "XDG_CACHE_HOME"):
        require(key in os.environ and Path(os.environ[key]).resolve().is_relative_to(root),
                f"{key} must be inside scratch")
    agent = root / "agent"
    engine = root / "ComfyUI"
    node = root / "provider" / SLUG
    for name, folder, rev in (("agent", agent, AGENT), ("comfy", engine, COMFY), ("node", node, NODE)):
        identity["checkouts"][name] = verify_checkout(folder, rev)
    expected_script = git(agent, "show", f"{script_commit}:{SCRIPT.as_posix()}")
    script = Path(__file__).resolve().read_bytes()
    require(expected_script == script and sha256(script) == script_sha,
            "driver bytes do not match approved commit/hash")
    commit_header = git(agent, "cat-file", "-p", script_commit).split(b"\n\n", 1)[0]
    parents = [line.split()[1].decode() for line in commit_header.splitlines() if line.startswith(b"parent ")]
    require(parents == [U6], "driver must be an authorized sole-parent U6 successor")
    identity["script"] = {"commit": script_commit, "sha256": script_sha, "bytes": len(script)}
    require(git(agent, "diff-tree", "--no-commit-id", "--name-only", "-r", U6,
                script_commit).decode().splitlines() == [SCRIPT.as_posix()],
            "driver successor changes more than the authorized script")
    verify_node_source(node)
    identity["pre_capture_bytes"] = disk_bytes(root)
    require(identity["pre_capture_bytes"] <= PRE_LIMIT, "insufficient scratch headroom")
    return True


def cpu_packages(root, identity):
    pins = json.loads((root / "agent/astrid/packs/h3_av/testkit/engine.json").read_text())
    require(pins["comfyui"]["revision"] == COMFY, "CC-14 ComfyUI pin drift")
    required = {**pins["packages"], "torchaudio": "2.10.0+cpu"}
    actual = {}
    for key in required:
        try:
            actual[key] = importlib.metadata.version(key)
        except importlib.metadata.PackageNotFoundError:
            actual[key] = None
    identity["required_packages"] = required
    identity["actual_packages"] = actual
    require(actual == required, "exact CPU dependency versions missing or changed")


def schema_audit_guard(observed):
    """Python audit control, not a hostile-code or OS sandbox."""
    active = True

    def audit(event, args):
        if active and event in {"socket.connect", "socket.bind", "socket.getaddrinfo", "socket.gethostbyname",
                                "socket.gethostbyname_ex", "socket.getnameinfo", "subprocess.Popen", "os.system",
                                "os.exec", "os.posix_spawn", "os.fork", "os.forkpty"}:
            observed["forbidden_audit_events"].append(event)
            raise PermissionError(f"schema capture forbids {event}")

    def stop():
        nonlocal active
        active = False

    sys.addaudithook(audit)
    return stop


def capture_schema(root, out, identity):
    cpu_packages(root, identity)
    engine = root / "ComfyUI"
    node_root = root / "provider" / SLUG
    state = root / "comfy-state"
    for relative in ("input", "output", "temp", "user", "models/loras", "custom_nodes"):
        (state / relative).mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(engine))
    # An unserved registration sink, explicitly not a server or fake node implementation.
    observed = {"forbidden_audit_events": []}
    stop_guard = schema_audit_guard(observed)
    raw_rows = {}
    registered = {}
    routes = None
    try:
        import comfy.options
        comfy.options.enable_args_parsing(False)
        from comfy.cli_args import args
        args.cpu = True
        args.base_directory = str(state)
        args.models_directory = str(state / "models")
        import torch
        require(torch.version.cuda is None and torch.version.hip is None, "not a CPU-only torch build")
        import folder_paths
        folder_paths.add_model_folder_path("custom_nodes", str(node_root.parent), is_default=True)
        import nodes
        from aiohttp.web_routedef import RouteTableDef
        from server import PromptServer
        from comfy_api.internal import _ComfyNodeInternal
        routes = RouteTableDef()
        PromptServer.instance = SimpleNamespace(routes=routes)
        before = set(nodes.NODE_CLASS_MAPPINGS)
        require(not ALL_CLASSES.intersection(before), "initial node class collision")
        try:
            loaded = asyncio.run(nodes.load_custom_node(str(node_root), ignore=before))
        finally:
            observed["registered_new_classes"] = sorted(set(nodes.NODE_CLASS_MAPPINGS) - before)
            observed["registered_routes"] = sorted(f"{r.method} {r.path}" for r in routes)
        observed["load_returned"] = loaded
        module = sys.modules.get(str(node_root).replace(".", "_x_"))
        observed["rack_provider"] = getattr(module, "RACK_PROVIDER", None)
        # Upstream catches rack import errors and can return True with five legacy nodes.
        require(loaded and set(observed["registered_new_classes"]) == ALL_CLASSES,
                "standalone registration incomplete or unexpected classes")
        require(observed["rack_provider"] == SLUG, "standalone rack owner not established")
        for name in sorted(ALL_CLASSES):
            cls = nodes.NODE_CLASS_MAPPINGS[name]
            require(issubclass(cls, _ComfyNodeInternal), f"not a registered V3 node: {name}")
            require(cls.RELATIVE_PYTHON_MODULE == f"custom_nodes.{SLUG}", f"wrong class owner: {name}")
            require(Path(inspect.getfile(cls)).resolve().is_relative_to(node_root), f"wrong source root: {name}")
            input_types = cls.INPUT_TYPES()
            write_json(out / f"input-types-{name}.json", input_types)
            row = cls.GET_NODE_INFO_V1()  # exact pinned server.py:754-757 V3 serializer
            registered[name] = {"function": cls.FUNCTION, "module": cls.RELATIVE_PYTHON_MODULE}
            # Keep raw actual values independently before testing parity.
            raw_rows[name] = {"input_types": input_types, "object_info": row}
            write_json(out / f"schema-{name}.json", raw_rows[name])
            require(row["input"] == input_types and row["name"] == name,
                    f"runtime V3 schema projection differs: {name}")
            require(cls.FUNCTION == "EXECUTE_NORMALIZED", f"unexpected V3 function: {name}")
        require(not observed["forbidden_audit_events"], "forbidden schema audit event was attempted")
    finally:
        stop_guard()
        # Preserve observed partial registration and raw schemas on import/schema failure.
        write_json(out / "schema-observations.json", {"registration": observed, "functions": registered,
                                                       "captured_class_names": sorted(raw_rows),
                                                       "server": "unserved RouteTableDef only; no HTTP request"})
    all_rows = {name: raw_rows[name]["object_info"] for name in sorted(ALL_CLASSES)}
    write_json(out / "dials-object-info-all.json", all_rows)
    write_json(out / "dials-object-info.json", {name: all_rows[name] for name in sorted(EXPOSED)})
    return True


def source_and_admission(root, out, identity):
    agent = root / "agent"
    poms = root / "poms"
    identity["checkouts"]["poms"] = verify_checkout(poms, POMS)
    identity["checkouts"]["runtime"] = verify_checkout(root / "runtime", RUNTIME)
    lock = json.loads((agent / "runtime.lock.json").read_text())
    require(lock["source_commit"] == RUNTIME, "Runtime lock drift")
    receipt_bytes = git(agent, "show", f"{U6}:{(FIXTURE / 'source.json').as_posix()}")
    require(git_blob(receipt_bytes) == "b670b81a34f1e42b6a397d4d09421e430e36ba3c", "source receipt drift")
    receipt = json.loads(receipt_bytes)
    require(receipt["repository"] == "banodoco/poms_packs" and receipt["commit"] == POMS,
            "Poms source identity mismatch")
    pack = poms / "dials"
    listed = set(git(poms, "ls-tree", "-r", "--name-only", "HEAD", "dials").decode().splitlines())
    require(listed == {f"dials/{name}" for name in receipt["blobs"]}, "Poms file set drift")
    for name, expected in receipt["blobs"].items():
        data = (pack / name).read_bytes()
        mirror = git(agent, "show", f"{U6}:{(FIXTURE / 'dials' / name).as_posix()}")
        require(data == mirror and git_blob(data) == expected, f"source/mirror mismatch: {name}")
    contract = json.loads((pack / "data/source-contract.json").read_text())
    require(contract["repository"] == NODE_REPO and contract["commit"] == NODE
            and set(contract["classes"]) == ALL_CLASSES, "Dials node source contract drift")
    identity["source_receipt"] = receipt
    from astrid.core.extensions.model import parse_contribution, parse_point
    from astrid.packs.h3_av.shared.contributions import ProviderContribution, assemble_snapshot
    from astrid.packs.h3_av.shared.generation import LIMITS

    rules = runpy.run_path(str(pack / "admission.py"))
    point = parse_point(agent / POINT, owner="h3_av")
    providers = []
    for key in ("library", "make_dial", "rack"):
        path = pack / "extensions/h3_av.provider" / f"{key}.yaml"
        parsed = parse_contribution(path, pack="dials", pack_root=pack, scope="installed", point=point,
                                    text=path.read_text())
        callback = None
        if key != "library":
            function = {"make_dial": "admit_make", "rack": "admit_rack"}[key]
            require(parsed.fields["admit"] == f"../../admission.py:{function}", "admission callback drift")
            callback = rules[function]
        providers.append(ProviderContribution(parsed.id, parsed.api,
            {"pack": parsed.pack, "version": parsed.version, "digest": parsed.digest}, parsed.fields, callback))
    # These are actual point-parser + assemble_snapshot calls using exact Poms rules.
    library = assemble_snapshot(LIMITS, providers, selected=["dials.library"], job_facts={"steps": 1})
    require(tuple(library.document["selected"]) == ("dials.library",)
            and not library.document["node_requirements"], "library is not a no-node data contribution")
    write_json(out / "library-metadata-snapshot.json", {"snapshot_digest": library.digest,
                "snapshot": library.as_dict(), "qualification": "metadata only, not a sampler selection"})
    results = []
    row = {"dial": "dials.motion", "strength": 1}
    cases = [("dials.make_dial", {"mode": mode}, "managed asset action")
             for mode in ("prompts", "pictures", "videos")]
    cases.extend([
        ("dials.rack", {"rows": [row]}, "data-point-to-worker binding"),
        ("dials.rack", {"scope": "left", "rows": [row]}, "per-branch"),
        ("dials.rack", {"rows": [{**row, "envelope": "early"}, {**row, "hold": True}]}, "Hold rows and step"),
        ("dials.rack", {"rows": [{**row, "time": {"type": "audio"}}]}, "curve_audio"),
    ])
    for case_number, (owner, params, expected) in enumerate(cases):
        try:
            snapshot = assemble_snapshot(LIMITS, providers, selected=[owner],
                        job_facts={"steps": 1, "parameters": {owner: params}})
        except ValueError as exc:
            results.append({"owner": owner, "parameters": params, "status": "refused",
                            "message": str(exc), "matches_expected": expected in str(exc)})
        else:
            results.append({"owner": owner, "parameters": params, "status": "unexpected_admission",
                            "snapshot_digest": snapshot.digest, "snapshot": snapshot.as_dict()})
        write_json(out / f"admission-case-{case_number:02d}.json", results[-1])
    for case_number, owner in enumerate(("dials.make_dial", "dials.rack"), start=len(cases)):
        try:
            snapshot = assemble_snapshot(LIMITS, providers, used_kinds=[owner])
        except ValueError as exc:
            results.append({"owner": owner, "selection": "used_kind", "status": "refused",
                            "message": str(exc), "matches_expected": "capability is unavailable" in str(exc)})
        else:
            results.append({"owner": owner, "selection": "used_kind", "status": "unexpected_admission",
                            "snapshot_digest": snapshot.digest, "snapshot": snapshot.as_dict()})
        write_json(out / f"admission-case-{case_number:02d}.json", results[-1])
    loop_reason = rules["rack_rule_refusal"]([{
        **row, "time": {"type": "keys", "points": [[0, 0], [1, 1]]},
    }], loop_owns_arrangement=True)
    write_json(out / "admission-results.json", {"qualification": "isolated test admission, not installed host custody",
               "results": results, "source_predicate_only": {"loop": loop_reason},
               "measurement": "not_run: no admitted executable contribution or genuine adapter"})
    require(all(r["status"] == "refused" and r.get("matches_expected") for r in results),
            "unexpected executable admission or refusal; do not measure")
    require(loop_reason and "self-arranging loops" in loop_reason, "loop predicate did not refuse")
    return True


def artifact_inventory(out):
    require(out.is_dir() and not out.is_symlink(), "unsafe artifact output directory")
    result = {}
    for directory, subdirs, files in os.walk(out, followlinks=False):
        for name in subdirs + files:
            require(not (Path(directory) / name).is_symlink(), "unexpected artifact symlink")
        for name in sorted(files):
            path = Path(directory) / name
            require(path.is_file(), "unexpected nonregular artifact")
            data = path.read_bytes()
            result[path.relative_to(out).as_posix()] = {"sha256": sha256(data), "bytes": len(data)}
    return result


def run_capture(root, script_commit, script_sha):
    root = root.resolve(strict=True)
    out = root / "out"
    # No overwrite or fake receipt after an earlier attempt.
    out.mkdir(exist_ok=False)
    output_stat = out.stat()

    def require_original_output():
        require(out.is_dir() and not out.is_symlink(), "unsafe artifact output directory")
        current = out.stat()
        require((current.st_dev, current.st_ino) == (output_stat.st_dev, output_stat.st_ino),
                "artifact output directory was replaced")

    identity = {"expected": {"agent": AGENT, "u6_fixture": U6, "poms": POMS, "comfy": COMFY,
                            "runtime": RUNTIME, "node": NODE}, "checkouts": {}, "stages": {},
                "qualification": "schema and refusal diagnostic only; not production-host custody"}
    stages = identity["stages"]
    for key in ("preflight", "schema", "admission", "measurement", "postflight"):
        stages[key] = {"status": "not_run"}
    stages["measurement"] = {"status": "not_run", "reason": "No admitted executable Dials snapshot or per-provider adapter"}
    exit_code = 1
    try:
        if stage(stages, "preflight", lambda: preflight(root, script_commit, script_sha, identity)):
            # Independent stages. A schema error does not erase/refuse admission evidence,
            # nor does a parser/Runtime failure suppress actual schemas.
            schema_ok = stage(stages, "schema", lambda: capture_schema(root, out, identity))
            admission_ok = stage(stages, "admission", lambda: source_and_admission(root, out, identity))
            if admission_ok:
                stages["admission"]["status"] = "refused"
                stages["admission"]["reason"] = "all executable selections refused as declared; library metadata only"
            def postflight():
                identity["post_capture_bytes"] = disk_bytes(root)
                require(identity["post_capture_bytes"] <= FINAL_LIMIT, "scratch allowance exceeded")
                return True
            post_ok = stage(stages, "postflight", postflight)
            if schema_ok and admission_ok and post_ok:
                exit_code = 2  # complete diagnostic; no executable measurement
    finally:
        # Preserve facts on failure. No footprint-result or verified receipt is written.
        identity["inner_exit"] = exit_code
        try:
            identity["package_inventory"] = sorted((d.metadata.get("Name"), d.version)
                                                    for d in importlib.metadata.distributions()
                                                    if d.metadata.get("Name"))
        except Exception as exc:
            identity["package_inventory_error"] = failure(exc)
            identity["inner_exit"] = exit_code = 1
        try:
            require_original_output()
            identity["artifacts"] = artifact_inventory(out)
        except Exception as exc:
            identity["artifact_inventory_error"] = failure(exc)
            identity["inner_exit"] = exit_code = 1
        # If the directory is unsafe or the disk cannot record a ledger, exit nonzero.
        require_original_output()
        write_json(out / "capture-identity.json", identity)
    return exit_code


def self_checks():
    """Bounded stdlib controls. No engine, external provider, network or actual capture."""
    import ast
    import tempfile
    import unittest
    from unittest.mock import patch

    class Checks(unittest.TestCase):
        def diagnostic(self, *, preflight_error=None, schema_error=None,
                       admission_error=None, post_bytes=0, inventory_error=None):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                called = []

                def before(*args):
                    called.append("preflight")
                    if preflight_error is not None:
                        raise preflight_error
                    return True

                def schema(root, out, identity):
                    called.append("schema")
                    write_json(out / "synthetic-schema.json", {"test_only": True})
                    if schema_error is not None:
                        raise schema_error
                    return True

                def admission(root, out, identity):
                    called.append("admission")
                    write_json(out / "synthetic-refusals.json", {"test_only": True})
                    if admission_error is not None:
                        raise admission_error
                    return True

                with (patch(__name__ + ".preflight", before),
                      patch(__name__ + ".capture_schema", schema),
                      patch(__name__ + ".source_and_admission", admission),
                      patch(__name__ + ".disk_bytes", return_value=post_bytes),
                      patch("importlib.metadata.distributions", return_value=[]),
                      patch(__name__ + ".artifact_inventory", side_effect=inventory_error,
                            wraps=artifact_inventory)):
                    code = run_capture(root, "test-only", "test-only")
                out = root / "out"
                ledger = json.loads((out / "capture-identity.json").read_bytes())
                self.assertEqual(ledger["inner_exit"], code)
                self.assertEqual(ledger["stages"]["measurement"]["status"], "not_run")
                self.assertFalse((out / "verified-receipt.json").exists())
                self.assertFalse((out / "footprint-result.json").exists())
                for name, info in ledger.get("artifacts", {}).items():
                    data = (out / name).read_bytes()
                    self.assertEqual(info, {"sha256": sha256(data), "bytes": len(data)})
                return code, ledger, called

        def test_complete_diagnostic_is_not_measurement(self):
            code, ledger, called = self.diagnostic()
            self.assertEqual(code, 2)
            self.assertEqual(called, ["preflight", "schema", "admission"])
            self.assertEqual(ledger["stages"]["schema"]["status"], "success")
            self.assertEqual(ledger["stages"]["admission"]["status"], "refused")
            self.assertEqual(ledger["stages"]["postflight"]["status"], "success")
            self.assertEqual(set(ledger["artifacts"]), {"synthetic-schema.json", "synthetic-refusals.json"})

        def test_preflight_failure_blocks_both(self):
            code, ledger, called = self.diagnostic(preflight_error=ValueError("synthetic preflight"))
            self.assertEqual((code, called), (1, ["preflight"]))
            self.assertEqual(ledger["stages"]["preflight"]["exception"]["message"], "synthetic preflight")
            for key in ("schema", "admission", "postflight"):
                self.assertEqual(ledger["stages"][key]["status"], "not_run")

        def test_schema_failure_preserves_independent_refusals(self):
            code, ledger, called = self.diagnostic(schema_error=RuntimeError("synthetic schema"))
            self.assertEqual(code, 1)
            self.assertEqual(called, ["preflight", "schema", "admission"])
            self.assertEqual(ledger["stages"]["schema"]["status"], "error")
            self.assertEqual(ledger["stages"]["admission"]["status"], "refused")
            self.assertIn("synthetic-schema.json", ledger["artifacts"])
            self.assertIn("synthetic-refusals.json", ledger["artifacts"])

        def test_admission_failure_preserves_independent_schema(self):
            code, ledger, called = self.diagnostic(admission_error=ValueError("unexpected admission"))
            self.assertEqual(code, 1)
            self.assertEqual(ledger["stages"]["schema"]["status"], "success")
            self.assertEqual(ledger["stages"]["admission"]["status"], "error")
            self.assertIn("synthetic-schema.json", ledger["artifacts"])

        def test_partial_binary_and_interrupt_evidence(self):
            error = subprocess.TimeoutExpired(["test-only"], 3, output=b"\xff\x00", stderr=b"\x80")
            code, ledger, called = self.diagnostic(schema_error=error, admission_error=KeyboardInterrupt())
            self.assertEqual(code, 1)
            exc = ledger["stages"]["schema"]["exception"]
            self.assertEqual(exc["timeout"], 3)
            self.assertEqual(base64.b64decode(exc["stdout_base64"]), b"\xff\x00")
            self.assertEqual(base64.b64decode(exc["stderr_base64"]), b"\x80")
            self.assertEqual(ledger["stages"]["admission"]["exception"]["type"], "KeyboardInterrupt")

        def test_postflight_and_inventory_errors_are_not_success(self):
            code, ledger, _ = self.diagnostic(post_bytes=FINAL_LIMIT + 1)
            self.assertEqual(code, 1)
            self.assertEqual(ledger["stages"]["postflight"]["status"], "error")
            self.assertIn("synthetic-schema.json", ledger["artifacts"])
            code, ledger, _ = self.diagnostic(inventory_error=OSError("synthetic inventory"))
            self.assertEqual(code, 1)
            self.assertIn("artifact_inventory_error", ledger)

        def test_no_overwrite_and_unsafe_inventory(self):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                out = root / "out"
                out.mkdir()
                write_json(out / "earlier.json", {"unchanged": True})
                before = (out / "earlier.json").read_bytes()
                with self.assertRaises(FileExistsError):
                    run_capture(root, "test-only", "test-only")
                with self.assertRaises(FileExistsError):
                    write_json(out / "earlier.json", {"changed": True})
                self.assertEqual((out / "earlier.json").read_bytes(), before)
                (out / "link").symlink_to(root, target_is_directory=True)
                with self.assertRaisesRegex(ValueError, "symlink"):
                    artifact_inventory(out)

        def test_replaced_output_cannot_get_ledger(self):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)

                def replace_output(root, out, identity):
                    out.rename(root / "original")
                    out.mkdir()
                    return True

                with (patch(__name__ + ".preflight", return_value=True),
                      patch(__name__ + ".capture_schema", replace_output),
                      patch(__name__ + ".source_and_admission", return_value=True),
                      patch(__name__ + ".disk_bytes", return_value=0),
                      patch("importlib.metadata.distributions", return_value=[])):
                    with self.assertRaisesRegex(ValueError, "replaced"):
                        run_capture(root, "test-only", "test-only")
                self.assertFalse((root / "out/capture-identity.json").exists())

        def test_sparse_source_checks(self):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / ".git").mkdir()
                (root / ".git/ignored").write_bytes(b"not source")
                (root / "node.py").write_bytes(b"synthetic source")
                with patch(__name__ + ".NODE_BLOBS", {"node.py": git_blob(b"synthetic source")}):
                    verify_node_source(root)
                    (root / "extra.py").write_bytes(b"extra")
                    with self.assertRaisesRegex(ValueError, "file set"):
                        verify_node_source(root)
                    (root / "extra.py").unlink()
                    (root / "node.py").write_bytes(b"changed")
                    with self.assertRaisesRegex(ValueError, "blob mismatch"):
                        verify_node_source(root)

        def test_audit_guard_synthetic_event_and_no_measure_call(self):
            observed = {"forbidden_audit_events": []}
            stop = schema_audit_guard(observed)
            try:
                with self.assertRaises(PermissionError):
                    sys.audit("socket.connect", None, None)
            finally:
                stop()
            sys.audit("socket.connect", None, None)  # synthetic event, not a connection
            self.assertEqual(observed["forbidden_audit_events"], ["socket.connect"])
            tree = ast.parse(Path(__file__).read_bytes())
            self.assertFalse(any(isinstance(node, ast.Call) and
                (getattr(node.func, "id", None) == "measure" or getattr(node.func, "attr", None) == "measure")
                for node in ast.walk(tree)))

    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Checks))
    return 0 if result.wasSuccessful() else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="run synthetic stdlib controls only")
    parser.add_argument("--scratch", type=Path)
    parser.add_argument("--script-commit")
    parser.add_argument("--script-sha256")
    args = parser.parse_args()
    fields = (args.scratch, args.script_commit, args.script_sha256)
    if args.self_test:
        if any(value is not None for value in fields):
            parser.error("--self-test cannot be combined with capture arguments")
        return self_checks()
    if any(value is None for value in fields):
        parser.error("capture requires --scratch, --script-commit and --script-sha256")
    return run_capture(*fields)


if __name__ == "__main__":
    raise SystemExit(main())

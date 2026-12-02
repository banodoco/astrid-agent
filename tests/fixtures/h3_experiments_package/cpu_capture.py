"""Proposed U4 capture driver AND CC-14 adapter; no install or production admission.

Place this file at scratch/provider/cpu_capture.py, beside the clean pinned
ComfyUI-MiniMaxH3-Experiment checkout. Run once from the scratch root. The
Agent tree is the accepted beta-metadata union; the script is a separate
reviewed test-only blob from the sole U4 task branch.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

AGENT = "cebc8cfe7d3b64f627eceba50ef9815d0f5e1bd2"
COMFY = "6bfaacc67c2103481e5f0c84d75257cd0581d86a"
NODE = "14cc4824d965f7c900b427b4d2d0241c8e7df58c"
POMS = "9cd012022cd3381010a991761d47b152dd55e3a5"
RUNTIME = "6edc705decbd5218ac9bb4278d7655e6e7f67537"
SLUG = "ComfyUI-MiniMaxH3-Experiment"
REPO = "https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment.git"
FIXTURE = Path("tests/fixtures/h3_experiments_package")
SCRIPT = FIXTURE / "cpu_capture.py"
POINT = Path("astrid/packs/h3_av/extensions/points/provider.yaml")
OWNER = "h3_experiments.timeline_offset"
SECONDS = 2.0
# Keep margin for the tiny step, logs, temporary files and JSON receipts.
PRE_CAPTURE_BYTES = 1_800_000_000
TOTAL_SCRATCH_BYTES = 2_000_000_000
CLASSES = {
    "mask_profile": "H3ExperimentsMaskProfile",
    "omni_reference_blend": "H3ExperimentsOmniReferenceBlend",
    "virtual_head_start": "H3ExperimentsVirtualHeadStart",
    "timeline_offset": "H3ExperimentsGeneratedTimelineOffset",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args])


def verify_checkout(root, revision):
    require(git(root, "rev-parse", "HEAD").decode().strip() == revision,
            f"wrong checkout: {root}")
    require(not git(root, "status", "--porcelain", "--untracked-files=all").strip(),
            f"dirty checkout: {root}")


def disk_bytes(root):
    # Linux venue; include Git objects, venv/cache (if inside scratch), and outputs.
    return int(subprocess.check_output(["du", "-sb", str(root)]).split()[0])


def write_json(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, sort_keys=True, ensure_ascii=False,
                  allow_nan=False)
        stream.write("\n")


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_pack(agent):
    fixture = agent / FIXTURE
    pack = fixture / "h3_experiments"
    receipt = json.loads((fixture / "source.json").read_text())
    require(receipt["repository"] == "banodoco/poms_packs"
            and receipt["commit"] == POMS and receipt["subpath"] == pack.name,
            "wrong Poms identity")
    require(set(receipt["blobs"]) == {p.relative_to(pack).as_posix()
                                      for p in pack.rglob("*") if p.is_file()},
            "Poms mirror file set changed")
    for relative, expected in receipt["blobs"].items():
        data = (pack / relative).read_bytes()
        require(hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
                == expected, f"Poms mirror blob mismatch: {relative}")
    node_source = json.loads((pack / "node-source.json").read_text())
    require(node_source["commit"] == NODE and node_source["repository"] == REPO
            and set(node_source["object_info"]["classes"]) == set(CLASSES.values()),
            "wrong optional-node identity")
    return pack, receipt


def load_package(root, name):
    spec = importlib.util.spec_from_file_location(
        name, root / "__init__.py", submodule_search_locations=[str(root)])
    require(spec is not None and spec.loader is not None, "no node package loader")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def build(context):
    """CC-14 invokes this in the observed child, not in the parent."""
    # The adjacent checked-out upstream Python files are inside the adapter
    # parent's source-hash/observer root. Import is inside measurement.
    root = Path(__file__).resolve().parent / SLUG
    package = load_package(root, "_u4_exact_experiments")
    cls = package.NODE_CLASS_MAPPINGS[CLASSES["timeline_offset"]]
    require(cls.FUNCTION == "execute", "node execution contract changed")
    result = getattr(cls(), cls.FUNCTION)(model=context.patcher,
                                          forward_seconds=SECONDS)
    require(isinstance(result, dict) and len(result["result"]) == 1,
            "wrong Timeline Offset result envelope")
    context.patcher = result["result"][0]


def admit_measurement(agent, pack, output):
    """Genuine isolated admission from exact manifests/rules, not host custody."""
    from astrid.core.extensions.model import parse_contribution, parse_point
    from astrid.packs.h3_av.shared.contributions import (
        ProviderContribution, assemble_snapshot,
    )
    from astrid.packs.h3_av.shared.generation import LIMITS

    point = parse_point(agent / POINT, owner="h3_av")
    spec = importlib.util.spec_from_file_location("_u4_exact_admit", pack / "admit.py")
    require(spec is not None and spec.loader is not None, "no admission loader")
    rules = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rules)
    providers = {}
    for key in CLASSES:
        manifest = parse_contribution(
            pack / "extensions/h3_av.provider" / f"{key}.yaml",
            pack=pack.name, pack_root=pack, scope="installed", point=point,
        )
        require(manifest.status == "experimental" and
                manifest.fields["admit"] == f"admit.py:admit_{key}",
                f"wrong provider declaration: {key}")
        providers[key] = ProviderContribution(
            manifest.id, manifest.api,
            {"pack": manifest.pack, "version": manifest.version,
             "digest": manifest.digest}, manifest.fields,
            getattr(rules, f"admit_{key}"),
        )
    refusals = {}
    for key in ("mask_profile", "omni_reference_blend", "virtual_head_start"):
        p = providers[key]
        # The standalone Mask Profile is declared by the exact pack. This
        # fixture admission is not a trusted installed action grant.
        try:
            assemble_snapshot(LIMITS, [p], selected=[p.id],
                              admitted_actions=("h3_experiments.mask_profile",))
        except ValueError as exc:
            reason = getattr(rules, f"admit_{key}")({})
            require(reason in str(exc), f"unexpected refusal: {key}: {exc}")
            refusals[p.id] = str(exc)
        else:
            raise ValueError(f"unexpected selected admission: {p.id}")
    write_json(output / "refusals.json", refusals)
    p = providers["timeline_offset"]
    snapshot = assemble_snapshot(
        LIMITS, [p], selected=[OWNER],
        job_facts={"steps": 1, "parameters": {OWNER: {"forward_seconds": SECONDS}}},
    )
    require(list(snapshot.document["selected"]) == [OWNER]
            and snapshot.document["job_facts"]["parameters"][OWNER]["forward_seconds"]
            == SECONDS, "adapter does not match frozen selection/parameters")
    write_json(output / "snapshot.json", {"document": snapshot.as_dict(),
                                          "digest": snapshot.digest})
    return snapshot


def capture_schemas(engine, node_root, output):
    """Call real V1 registered INPUT_TYPES; no HTTP listener or graph execution."""
    sys.path.insert(0, str(engine))
    import comfy.options
    comfy.options.enable_args_parsing(False)
    from comfy.cli_args import args
    args.cpu = True
    import torch
    require(torch.version.cuda is None and torch.version.hip is None,
            "not a CPU-only torch build")
    import nodes

    before = set(nodes.NODE_CLASS_MAPPINGS)
    require(not (set(CLASSES.values()) & before), "node class collision")
    require(asyncio.run(nodes.load_custom_node(str(node_root))),
            "real Comfy custom-node import failed")
    result = {}
    functions = {}
    for name in CLASSES.values():
        cls = nodes.NODE_CLASS_MAPPINGS[name]
        require(cls.RELATIVE_PYTHON_MODULE == f"custom_nodes.{SLUG}",
                f"wrong registered module: {name}")
        inputs = cls.INPUT_TYPES()
        # The fields consumed by VibeComfy's raw object-info serializer, taken
        # directly from registered V1 class methods/attributes, not a manifest
        # or a fabricated /object_info HTTP response.
        row = {"input": inputs,
               "input_order": {k: list(v) for k, v in inputs.items()},
               "is_input_list": getattr(cls, "INPUT_IS_LIST", False),
               "output": cls.RETURN_TYPES,
               "output_is_list": getattr(cls, "OUTPUT_IS_LIST", [False] * len(cls.RETURN_TYPES)),
               "output_name": getattr(cls, "RETURN_NAMES", cls.RETURN_TYPES),
               "name": name, "display_name": nodes.NODE_DISPLAY_NAME_MAPPINGS.get(name, name),
               "description": getattr(cls, "DESCRIPTION", ""),
               "python_module": cls.RELATIVE_PYTHON_MODULE,
               "category": getattr(cls, "CATEGORY", "sd"),
               "output_node": bool(getattr(cls, "OUTPUT_NODE", False)),
               "has_intermediate_output": bool(getattr(cls, "HAS_INTERMEDIATE_OUTPUT", False)),
               "search_aliases": getattr(cls, "SEARCH_ALIASES", [])}
        for attribute, key in (("OUTPUT_TOOLTIPS", "output_tooltips"),
                               ("API_NODE", "api_node"),
                               ("ESSENTIALS_CATEGORY", "essentials_category")):
            if hasattr(cls, attribute):
                row[key] = getattr(cls, attribute)
        for attribute in ("DEPRECATED", "EXPERIMENTAL", "DEV_ONLY"):
            if getattr(cls, attribute, False):
                row[attribute.lower()] = True
        result[name] = row
        functions[name] = cls.FUNCTION
    write_json(output / "h3-experiments-object-info.json", result)
    write_json(output / "node-functions.json", functions)


def error_record(exc):
    """Record actual failures; never synthesize a measurement from an exception."""
    import base64
    import traceback

    row = {"type": type(exc).__name__, "message": str(exc),
           "traceback": "".join(traceback.format_exception(exc))}
    if isinstance(exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        row["child_returncode"] = getattr(exc, "returncode", None)
        if isinstance(exc, subprocess.TimeoutExpired):
            row["timeout_seconds"] = exc.timeout
        for key in ("stdout", "stderr"):
            value = getattr(exc, key, None)
            if isinstance(value, bytes):
                row[key] = {"encoding": "base64", "data": base64.b64encode(value).decode("ascii")}
            elif value is not None:
                row[key] = value
    return row


def run_stage(stages, name, action):
    stages[name] = {"status": "running"}
    try:
        result = action()
    except Exception as exc:
        stages[name] = {"status": "error", "error": error_record(exc)}
        print(f"{name}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None
    stages[name] = {"status": "success"}
    return result


def check_checkout(root, name, revision, verified):
    # Only a successfully checked clean checkout is listed as verified.
    verify_checkout(root, revision)
    verified[name] = revision


def preflight(root, script_commit, identity):
    agent, engine = root / "agent", root / "ComfyUI"
    node_root = root / "provider" / SLUG
    adapter = root / "provider" / "cpu_capture.py"
    identity["script_sha256"] = sha256(adapter)
    require(os.environ.get("CUDA_VISIBLE_DEVICES") == ""
            and os.environ.get("PYTHONDONTWRITEBYTECODE") == "1",
            "CPU-only and no-bytecode environment required")
    require(os.environ.get("HF_HUB_OFFLINE") == "1"
            and os.environ.get("TRANSFORMERS_OFFLINE") == "1",
            "offline model environment required")
    require(Path.home().resolve().is_relative_to(root), "HOME must be inside scratch")
    require(disk_bytes(root) <= PRE_CAPTURE_BYTES, "scratch budget has insufficient headroom")
    require(Path(__file__).resolve() == adapter, "wrong adapter location")
    require(len(script_commit) == 40 and all(c in "0123456789abcdef" for c in script_commit),
            "script must name its full reviewed commit")
    verified = identity["verified_checkouts"]
    check_checkout(agent, "agent", AGENT, verified)
    check_checkout(engine, "comfyui", COMFY, verified)
    check_checkout(node_root, "node", NODE, verified)
    require(git(agent, "show", f"{script_commit}:{SCRIPT.as_posix()}")
            == adapter.read_bytes(), "script bytes do not match reviewed commit")
    identity["script_verified"] = True
    require(set(p.name for p in adapter.parent.iterdir()) == {adapter.name, SLUG},
            "adapter source-hash root contains unrelated files")
    pins = json.loads((agent / "astrid/packs/h3_av/testkit/engine.json").read_text())
    require(pins["comfyui"]["revision"] == COMFY, "engine pin mismatch")
    versions = {**pins["packages"], "torchaudio": "2.10.0+cpu"}
    for name, version in versions.items():
        require(importlib.metadata.version(name) == version, f"dependency mismatch: {name}")


def guarded_schema_capture(root, output):
    # No listener, external connection, DNS lookup or subprocess during the
    # schema import/calls. Disable this narrow guard before the kit starts its
    # own child (CC-14 installs its own observation/guard there).
    schema_active = True

    def schema_audit(event, arguments):
        if schema_active and event in {
            "socket.connect", "socket.bind", "socket.getaddrinfo", "socket.gethostbyname",
            "socket.gethostbyaddr", "subprocess.Popen", "os.system", "os.posix_spawn",
            "os.fork", "os.forkpty",
        }:
            raise PermissionError(f"external effect in schema capture: {event}")

    sys.addaudithook(schema_audit)
    try:
        capture_schemas(root / "ComfyUI", root / "provider" / SLUG, output)
    finally:
        schema_active = False


def prepare_admission(root, output, identity):
    # Admission-specific prerequisites must not suppress the independent schema
    # capture. They are still required before selecting a footprint adapter.
    agent, runtime = root / "agent", root / "runtime"
    check_checkout(runtime, "runtime", RUNTIME, identity["verified_checkouts"])
    require(json.loads((agent / "runtime.lock.json").read_text())["source_commit"] == RUNTIME,
            "Agent Runtime lock mismatch")
    pack, receipt = verify_pack(agent)
    identity["poms_receipt"] = receipt
    sys.path.insert(0, str(runtime))
    sys.path.insert(0, str(agent))
    import astrid
    import runtime_protocol
    require(Path(runtime_protocol.__file__).resolve().is_relative_to(runtime),
            "wrong Runtime import origin")
    require(Path(astrid.__file__).resolve().is_relative_to(agent), "wrong Agent import origin")
    snapshot = admit_measurement(agent, pack, output)
    identity["snapshot_digest"] = snapshot.digest
    return snapshot


def measure_footprint(root, output, snapshot):
    require(disk_bytes(root) <= PRE_CAPTURE_BYTES, "scratch budget exceeded before CC-14")
    # measure spawns a fresh interpreter, so the schema-stage import cannot
    # hide optional-node import effects in the observed child.
    from astrid.packs.h3_av.shared.pack_testkit import measure
    adapter = root / "provider" / "cpu_capture.py"
    return measure(snapshot, {OWNER: f"{adapter}:build"}, engine=root / "ComfyUI",
                   scratch=output / "kit-scratch", receipt=output / "verified-receipt.json",
                   timeout=90)


def record_measurement(root, output, snapshot):
    result = measure_footprint(root, output, snapshot)
    # The raw result exists only if the real kit returned one. An exception is
    # recorded in the stage ledger, not turned into a footprint-result.json.
    write_json(output / "footprint-result.json", result)
    require(result["status"] in {"verified compiles", "refused"},
            "unexpected CC-14 result status")
    return result


def postflight(root, identity):
    verified = identity["postflight_checkouts"]
    for directory, name, revision in ((root / "agent", "agent", AGENT),
            (root / "ComfyUI", "comfyui", COMFY),
            (root / "provider" / SLUG, "node", NODE),
            (root / "runtime", "runtime", RUNTIME)):
        check_checkout(directory, name, revision, verified)
    identity["scratch_bytes"] = disk_bytes(root)
    require(identity["scratch_bytes"] <= TOTAL_SCRATCH_BYTES, "scratch budget exceeded")


def inventory_artifacts(output, identity):
    """Hash every surviving regular output, including nested raw kit files."""
    import stat

    require(not output.is_symlink() and output.is_dir(), "output root changed")
    artifacts = identity["artifacts"]
    errors = []

    def failed(path, exc):
        label = str(path.relative_to(output)) if path.is_relative_to(output) else str(path)
        errors.append(label)
        artifacts[label] = {"error": error_record(exc)}

    def walk_error(exc):
        failed(Path(exc.filename or output), exc)

    for directory, dirs, files in os.walk(output, onerror=walk_error, followlinks=False):
        base = Path(directory)
        for name in sorted(dirs):
            path = base / name
            if path.is_symlink():
                dirs.remove(name)
                failed(path, ValueError("will not follow output symlink"))
        for name in sorted(files):
            path = base / name
            relative = path.relative_to(output).as_posix()
            if relative == "capture-identity.json":
                continue
            try:
                info = path.lstat()
                require(stat.S_ISREG(info.st_mode), "will not hash a nonregular output")
                digest = hashlib.sha256()
                size = 0
                with path.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        digest.update(chunk)
                        size += len(chunk)
                require(size == info.st_size, "output changed while hashing")
                artifacts[relative] = {"sha256": digest.hexdigest(), "bytes": size}
            except (OSError, ValueError) as exc:
                failed(path, exc)
    require(not errors, f"could not inventory outputs: {', '.join(errors)}")


def package_inventory(identity):
    identity["packages"] = {d.metadata["Name"]: d.version
                            for d in importlib.metadata.distributions()}


def run_capture(root, script_commit):
    """Own one fresh output directory and retain a receipt on every ordinary failure."""
    output = root / "out"
    # Do not overwrite another attempt, even if its previous run failed.
    output.mkdir(exist_ok=False)
    initial_output = output.stat()
    stages = {name: {"status": "not_run", "reason": "prerequisites not yet satisfied"}
              for name in ("preflight", "schema", "admission", "footprint", "postflight",
                           "packages", "artifacts")}
    identity = {
        "agent": AGENT, "runtime": RUNTIME, "comfyui": COMFY, "node_repository": REPO,
        "node_commit": NODE, "poms_commit": POMS, "poms_receipt": None,
        "script_commit": script_commit, "script_sha256": None, "script_verified": False,
        "verified_checkouts": {}, "postflight_checkouts": {}, "snapshot_digest": None,
        "admission_scope": "isolated CC-14 test selection, not production host/worker admission",
        "packages": {}, "artifacts": {}, "stages": stages, "scratch_bytes": None,
        "inner_exit": 1,
    }
    try:
        run_stage(stages, "preflight", lambda: preflight(root, script_commit, identity))
        if stages["preflight"]["status"] == "success":
            # Schema and admission setup are independent. In particular, a
            # Runtime/import/manifest failure cannot suppress schema evidence.
            run_stage(stages, "schema", lambda: guarded_schema_capture(root, output))
            snapshot = run_stage(stages, "admission", lambda: prepare_admission(root, output, identity))
            if all(stages[name]["status"] == "success" for name in ("schema", "admission")):
                result = run_stage(stages, "footprint", lambda: record_measurement(root, output, snapshot))
                if stages["footprint"]["status"] == "success":
                    stages["footprint"]["measurement_status"] = result["status"]
                    if result["status"] == "refused":
                        stages["footprint"]["status"] = "refused"
            else:
                stages["footprint"]["reason"] = "requires successful guarded schema and isolated admission"
            run_stage(stages, "postflight", lambda: postflight(root, identity))
    except (Exception, KeyboardInterrupt, SystemExit) as exc:
        # Ordinary exceptions are captured by run_stage. An interruption must
        # stop dependent work but still leave a non-success receipt.
        identity["driver_error"] = error_record(exc)
        for row in stages.values():
            if row["status"] == "running":
                row.update(status="error", error=identity["driver_error"])
        print(f"driver: {type(exc).__name__}: {exc}", file=sys.stderr)
    finally:
        run_stage(stages, "packages", lambda: package_inventory(identity))
        run_stage(stages, "artifacts", lambda: inventory_artifacts(output, identity))
        required = ("preflight", "schema", "admission", "postflight", "packages", "artifacts")
        if "driver_error" not in identity and all(stages[name]["status"] == "success" for name in required):
            if stages["footprint"]["status"] == "success":
                identity["inner_exit"] = 0
            elif stages["footprint"]["status"] == "refused":
                identity["inner_exit"] = 2
        try:
            require(not output.is_symlink() and output.is_dir(), "output root changed")
            current_output = output.stat()
            require((current_output.st_dev, current_output.st_ino) ==
                    (initial_output.st_dev, initial_output.st_ino), "output directory replaced")
            write_json(output / "capture-identity.json", identity)
        except (OSError, ValueError, TypeError) as exc:
            # A full/unwritable filesystem cannot guarantee a durable receipt.
            # Never report success in this case; keep existing raw outputs.
            print(f"capture identity could not be written: {type(exc).__name__}: {exc}", file=sys.stderr)
            identity["inner_exit"] = 1
    return identity["inner_exit"]


def self_checks():
    """Stdlib-only orchestration tests. All capture/admission/engine calls are mocked."""
    from contextlib import ExitStack, redirect_stderr
    from io import StringIO
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    import unittest
    from unittest.mock import patch

    class CaptureEvidenceChecks(unittest.TestCase):
        def exercise(self, *, failure=None, exception=None, outcome="verified compiles"):
            calls = []

            def event(name):
                calls.append(name)
                if failure == name:
                    raise exception or RuntimeError(f"synthetic {name} failure")

            def fake_preflight(root, script_commit, identity):
                identity["script_sha256"] = "synthetic-script-hash"
                event("preflight")
                identity["script_verified"] = True

            def fake_schema(root, output):
                (output / "schema-raw.json").write_text("synthetic schema only\n")
                event("schema")

            def fake_admission(root, output, identity):
                (output / "admission-raw.json").write_text("synthetic admission only\n")
                event("admission")
                identity["snapshot_digest"] = "synthetic-snapshot"
                return SimpleNamespace(digest="synthetic-snapshot")

            def fake_measure(root, output, snapshot):
                self.assertEqual(snapshot.digest, "synthetic-snapshot")
                raw = output / "kit-scratch"
                raw.mkdir()
                (raw / "request.json").write_text("synthetic raw kit request\n")
                event("footprint")
                return {"status": outcome, "synthetic_self_check_only": True}

            def fake_postflight(root, identity):
                event("postflight")

            with TemporaryDirectory() as tmp, ExitStack() as stack:
                root = Path(tmp)
                for name, callback in (("preflight", fake_preflight),
                        ("guarded_schema_capture", fake_schema), ("prepare_admission", fake_admission),
                        ("measure_footprint", fake_measure), ("postflight", fake_postflight),
                        ("package_inventory", lambda identity: identity.update(packages={"synthetic": "0"}))):
                    stack.enter_context(patch.object(sys.modules[__name__], name, callback))
                stack.enter_context(redirect_stderr(StringIO()))
                code = run_capture(root, "synthetic-self-check")
                output = root / "out"
                report = json.loads((output / "capture-identity.json").read_text())
                self.assertEqual(report["inner_exit"], code)
                self.assertEqual(report["agent"], AGENT)
                self.assertEqual(report["node_commit"], NODE)
                self.assertEqual(report["script_commit"], "synthetic-self-check")
                self.assertEqual(report["script_sha256"], "synthetic-script-hash")
                files = {path.relative_to(output).as_posix() for path in output.rglob("*") if path.is_file()}
                self.assertEqual(set(report["artifacts"]), files - {"capture-identity.json"})
                for name, row in report["artifacts"].items():
                    data = (output / name).read_bytes()
                    self.assertEqual(row, {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})
                return report, calls, files

        def test_preflight_error(self):
            report, calls, files = self.exercise(failure="preflight")
            self.assertEqual(calls, ["preflight"])
            self.assertEqual(report["inner_exit"], 1)
            self.assertEqual(report["stages"]["preflight"]["status"], "error")
            for name in ("schema", "admission", "footprint"):
                self.assertEqual(report["stages"][name]["status"], "not_run")

        def test_admission_error_preserves_schema(self):
            report, calls, files = self.exercise(failure="admission")
            self.assertEqual(calls, ["preflight", "schema", "admission", "postflight"])
            self.assertEqual(report["stages"]["schema"]["status"], "success")
            self.assertEqual(report["stages"]["admission"]["status"], "error")
            self.assertEqual(report["stages"]["footprint"]["status"], "not_run")
            self.assertEqual(report["inner_exit"], 1)
            self.assertIn("schema-raw.json", files)
            self.assertNotIn("footprint-result.json", files)

        def test_schema_error_preserves_admission_but_blocks_measure(self):
            report, calls, files = self.exercise(failure="schema")
            self.assertEqual(calls, ["preflight", "schema", "admission", "postflight"])
            self.assertEqual(report["stages"]["schema"]["status"], "error")
            self.assertEqual(report["stages"]["admission"]["status"], "success")
            self.assertEqual(report["stages"]["footprint"]["status"], "not_run")
            self.assertEqual(report["inner_exit"], 1)
            self.assertIn("schema-raw.json", files)

        def test_kit_exceptions_are_not_measurements(self):
            for exc in (RuntimeError("synthetic kit child failed"),
                        subprocess.TimeoutExpired(["synthetic-child"], 90, output=b"partial\x00", stderr=b"err"),
                        KeyboardInterrupt()):
                with self.subTest(exception=type(exc).__name__):
                    report, calls, files = self.exercise(failure="footprint", exception=exc)
                    stage = report["stages"]["footprint"]
                    self.assertEqual(stage["status"], "error")
                    self.assertEqual(stage["error"]["type"], type(exc).__name__)
                    self.assertNotIn("measurement_status", stage)
                    self.assertEqual(report["inner_exit"], 1)
                    self.assertIn("kit-scratch/request.json", files)
                    self.assertNotIn("footprint-result.json", files)
                    self.assertNotIn("verified-receipt.json", files)
                    if isinstance(exc, subprocess.TimeoutExpired):
                        self.assertEqual(stage["error"]["timeout_seconds"], 90)
                        self.assertIsNone(stage["error"]["child_returncode"])
                        self.assertEqual(stage["error"]["stdout"], {"encoding": "base64", "data": "cGFydGlhbAA="})

        def test_returned_refusal_retains_actual_result(self):
            report, calls, files = self.exercise(outcome="refused")
            self.assertEqual(report["inner_exit"], 2)
            self.assertEqual(report["stages"]["footprint"], {"status": "refused", "measurement_status": "refused"})
            self.assertIn("footprint-result.json", files)
            self.assertNotIn("verified-receipt.json", files)

        def test_success_and_postflight_error(self):
            report, calls, files = self.exercise()
            self.assertEqual(report["inner_exit"], 0)
            self.assertEqual(report["stages"]["footprint"]["measurement_status"], "verified compiles")
            report, calls, files = self.exercise(failure="postflight")
            self.assertEqual(report["inner_exit"], 1)
            self.assertEqual(report["stages"]["postflight"]["status"], "error")
            self.assertIn("footprint-result.json", files)

        def test_no_overwrite_existing_attempt(self):
            with TemporaryDirectory() as tmp:
                root = Path(tmp)
                output = root / "out"
                output.mkdir()
                receipt = output / "capture-identity.json"
                receipt.write_bytes(b"old evidence")
                with self.assertRaises(FileExistsError):
                    run_capture(root, "synthetic-self-check")
                self.assertEqual(receipt.read_bytes(), b"old evidence")

        def test_schema_guard_blocks_synthetic_audit_event(self):
            with TemporaryDirectory() as tmp:
                root = Path(tmp)
                with patch.object(sys.modules[__name__], "capture_schemas",
                                  lambda *args: sys.audit("socket.connect", None, None)):
                    with self.assertRaisesRegex(PermissionError, "external effect in schema capture"):
                        guarded_schema_capture(root, root)
                # The actual audit hook must be inactive after a failed schema
                # stage, so the trusted kit can later own its child boundary.
                sys.audit("socket.connect", None, None)

        def test_inventory_does_not_follow_links(self):
            with TemporaryDirectory() as tmp:
                root = Path(tmp)
                output = root / "out"
                output.mkdir()
                (root / "outside").write_bytes(b"do not read")
                (output / "link").symlink_to(root / "outside")
                (output / "dir-link").symlink_to(root, target_is_directory=True)
                (output / "inside").write_bytes(b"retain")
                identity = {"artifacts": {}}
                with self.assertRaisesRegex(ValueError, "could not inventory outputs"):
                    inventory_artifacts(output, identity)
                self.assertEqual(set(identity["artifacts"]), {"link", "dir-link", "inside"})
                for name in ("link", "dir-link"):
                    self.assertIn("error", identity["artifacts"][name])
                    self.assertNotIn("sha256", identity["artifacts"][name])
                self.assertEqual(identity["artifacts"]["inside"]["sha256"], hashlib.sha256(b"retain").hexdigest())

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(CaptureEvidenceChecks)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path)
    parser.add_argument("--script-commit")
    parser.add_argument("--self-test", action="store_true", help="stdlib-only mocked receipt checks; no capture")
    opt = parser.parse_args()
    if opt.self_test:
        if opt.scratch is not None or opt.script_commit is not None:
            parser.error("--self-test cannot be combined with capture arguments")
        return self_checks()
    if opt.scratch is None or opt.script_commit is None:
        parser.error("capture requires --scratch and --script-commit")
    root = opt.scratch.resolve()
    # Only establish a receipt directory at the actual agreed driver location.
    # If this check or the exclusive mkdir fails, no safe new receipt exists.
    require(root.is_dir() and Path(__file__).resolve() == root / "provider" / "cpu_capture.py",
            "wrong scratch or adapter location")
    return run_capture(root, opt.script_commit)


if __name__ == "__main__":
    raise SystemExit(main())

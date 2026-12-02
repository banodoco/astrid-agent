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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--script-commit", required=True)
    opt = parser.parse_args()
    root = opt.scratch.resolve()
    agent, engine = root / "agent", root / "ComfyUI"
    runtime = root / "runtime"
    node_root = root / "provider" / SLUG
    adapter = root / "provider" / "cpu_capture.py"
    output = root / "out"
    require(os.environ.get("CUDA_VISIBLE_DEVICES") == ""
            and os.environ.get("PYTHONDONTWRITEBYTECODE") == "1",
            "CPU-only and no-bytecode environment required")
    require(os.environ.get("HF_HUB_OFFLINE") == "1"
            and os.environ.get("TRANSFORMERS_OFFLINE") == "1",
            "offline model environment required")
    require(Path.home().resolve().is_relative_to(root), "HOME must be inside scratch")
    require(disk_bytes(root) <= PRE_CAPTURE_BYTES, "scratch budget has insufficient headroom")
    require(Path(__file__).resolve() == adapter, "wrong adapter location")
    require(len(opt.script_commit) == 40 and all(c in "0123456789abcdef" for c in opt.script_commit),
            "script must name its full reviewed commit")
    verify_checkout(agent, AGENT)
    verify_checkout(engine, COMFY)
    verify_checkout(node_root, NODE)
    verify_checkout(runtime, RUNTIME)
    require(json.loads((agent / "runtime.lock.json").read_text())["source_commit"] == RUNTIME,
            "Agent Runtime lock mismatch")
    require(git(agent, "show", f"{opt.script_commit}:{SCRIPT.as_posix()}")
            == adapter.read_bytes(), "script bytes do not match reviewed commit")
    require(set(p.name for p in adapter.parent.iterdir()) == {adapter.name, SLUG},
            "adapter source-hash root contains unrelated files")
    pack, receipt = verify_pack(agent)
    pins = json.loads((agent / "astrid/packs/h3_av/testkit/engine.json").read_text())
    require(pins["comfyui"]["revision"] == COMFY, "engine pin mismatch")
    versions = {**pins["packages"], "torchaudio": "2.10.0+cpu"}
    for name, version in versions.items():
        require(importlib.metadata.version(name) == version, f"dependency mismatch: {name}")
    sys.path.insert(0, str(runtime))
    sys.path.insert(0, str(agent))
    import astrid
    import runtime_protocol
    require(Path(runtime_protocol.__file__).resolve().is_relative_to(runtime),
            "wrong Runtime import origin")
    require(Path(astrid.__file__).resolve().is_relative_to(agent), "wrong Agent import origin")
    output.mkdir(exist_ok=False)
    snapshot = admit_measurement(agent, pack, output)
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
        capture_schemas(engine, node_root, output)
    finally:
        schema_active = False
    require(disk_bytes(root) <= PRE_CAPTURE_BYTES, "scratch budget exceeded before CC-14")
    # measure spawns a fresh interpreter, so the schema-stage import cannot
    # hide optional-node import effects in the observed child.
    from astrid.packs.h3_av.shared.pack_testkit import measure
    result = measure(snapshot, {OWNER: f"{adapter}:build"}, engine=engine,
                     scratch=output / "kit-scratch", receipt=output / "verified-receipt.json",
                     timeout=90)
    write_json(output / "footprint-result.json", result)
    for directory, revision in ((agent, AGENT), (engine, COMFY), (node_root, NODE), (runtime, RUNTIME)):
        verify_checkout(directory, revision)
    require(disk_bytes(root) <= TOTAL_SCRATCH_BYTES, "scratch budget exceeded")
    write_json(output / "capture-identity.json", {
        "agent": AGENT, "runtime": RUNTIME, "comfyui": COMFY, "node_repository": REPO,
        "node_commit": NODE, "poms_receipt": receipt, "script_commit": opt.script_commit,
        "script_sha256": sha256(adapter), "snapshot_digest": snapshot.digest,
        "admission_scope": "isolated CC-14 test selection, not production host/worker admission",
        "packages": {d.metadata["Name"]: d.version for d in importlib.metadata.distributions()},
        "artifacts": {p.name: {"sha256": sha256(p), "bytes": p.stat().st_size}
                      for p in output.iterdir() if p.is_file()},
    })
    # A refused comparison remains a refusal. The raw schema and raw observed
    # result, if present, remain available without a success receipt.
    return 0 if result["status"] == "verified compiles" else 2


if __name__ == "__main__":
    raise SystemExit(main())

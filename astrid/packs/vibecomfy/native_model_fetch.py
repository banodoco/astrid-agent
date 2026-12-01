"""Receipt-bound model alignment inside the verified VibeComfy interpreter."""


def run_selected_fetch(workflow, actions, capsule, deadline, *, transfer, target_type, action_type,
                       safe_relative, root_and_destination, check_deadline, direct=False):
    """Run in the owned interpreter. A portable manifest alone cannot select a writer."""
    import hashlib
    import json
    import os
    import sys
    from pathlib import Path

    import httpx
    from vibecomfy import fetch
    from vibecomfy.commands._model_entries import model_entries_for_workflow
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import load_bundle

    if not actions or workflow not in capsule:
        raise ValueError("managed fetch has no selected actions or canonical capsule")
    target = target_type(**actions[0]["target"])
    configuration = None if direct else json.loads(os.environ["VIBECOMFY_COMFY_CONFIGURATION"])
    receipt = Path(target.root) / ".astrid-engine/install.json"

    def check():
        check_deadline(deadline)
        if direct:
            roots = fetch.resolve_asset_roots()
            nodes = os.environ.get("VIBECOMFY_CUSTOM_NODES_DIR", str(roots.comfyui / "custom_nodes"))
            if (target.interpreter != sys.executable or target.models_root != str(roots.models)
                    or target.custom_nodes_root != nodes):
                raise ValueError("direct fetch selected target changed")
        elif (str(Path(target.root) / "runtime") != configuration["runtime_root"]
                or target.interpreter != configuration["python"] or target.interpreter != sys.executable
                or target.models_root != configuration["models_root"]
                or target.models_root != os.environ["VIBECOMFY_MODELS_ROOT"]
                or target.custom_nodes_root != os.environ["VIBECOMFY_CUSTOM_NODES_DIR"]
                or not target.receipt_sha256):
            raise ValueError("managed fetch selected target changed")
        members = [(Path(p), h) for p, h in capsule.items()]
        if not direct or target.receipt_sha256:
            members.append((receipt, target.receipt_sha256))
        for path, digest in members:
            if not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents)):
                raise ValueError("managed fetch receipt or canonical capsule changed")
            if direct and digest is None and path != Path(workflow):
                if path.exists():
                    raise ValueError("direct fetch canonical capsule changed")
            elif not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise ValueError("managed fetch receipt or canonical capsule changed")

    check()
    bundle = load_bundle(Path(workflow), trust=Provenance.USER_CONFIRMED)
    bundle.require_canonical_authority("managed model fetch")
    entries = model_entries_for_workflow(bundle.workflow, workflow)
    declared = {}
    for entry in entries:
        path = fetch.local_path(entry, root=Path(target.models_root))
        if path in declared and declared[path] != entry:
            raise ValueError("conflicting managed model declarations")
        declared[path] = entry
    selected = []
    for row in actions:
        if target_type(**row["target"]) != target:
            raise ValueError("managed fetch selected multiple targets")
        action = action_type(**{**row, "target": target})
        _, path = root_and_destination(target.models_root, safe_relative(action.destination))
        entry = declared.get(path)
        # Missing digest or size in the capsule can be supplied by the already
        # verified recipe lock. A declared value can never override that lock.
        if (action.policy == "observed_url" and not direct):
            raise ValueError("managed fetch requires a locked digest")
        if (entry is None or "target_path" in entry or not entry.get("url") or not action.source_url
                or fetch._effective_fetch_url(entry["url"], entry.get("hf_revision")) != action.source_url
                or (entry.get("sha256") and entry["sha256"].removeprefix("sha256:") != action.sha256)
                or entry.get("size_bytes") not in (None, action.bytes)):
            raise ValueError("managed fetch source or destination differs from the admitted workflow")
        selected.append((action, entry))
    for action, entry in selected:
        # VibeComfy's native download uses httpx.stream in this interpreter.
        # Keep its TLS/proxy/redirect handling and the supervisor's cancellation.
        transfer(action, deadline=deadline, client=httpx, check=check, retain_prefix=False, source_entry=entry)


def native_selected_fetch_program():
    """Ship the controller's actual locked writer to the worker without importing Agent there."""
    import inspect

    from astrid.core.generation import asset_alignment as alignment
    from astrid.core.generation import engine_contracts as errors
    from astrid.core.generation import model_downloader as paths
    from astrid.core.generation.asset_gaps import _rename_noreplace
    from astrid.core.generation.selected_model_actions import (
        ModelAction,
        SelectedTarget,
    )

    header = ("from __future__ import annotations\n"
              "import contextlib,errno,hashlib,json,logging,math,os,re,sys,tempfile,time\n"
              "from dataclasses import dataclass\nfrom pathlib import Path,PurePosixPath\n"
              "RecipeError = RecipeValidationError = RuntimeError\n")
    shared = (errors.IntegrityError, errors.UnsafePathError, errors.DownloadError, errors.DeadlineExceeded,
              SelectedTarget, ModelAction, paths._safe_relative, paths._root_and_destination,
              paths._check_deadline, paths._digest, alignment._safe_path, _rename_noreplace,
              alignment._ResumingClient, alignment._SplicedResponse, alignment.fetch_verified,
              alignment._transfer_selected)
    sources = '\n'.join(inspect.getsource(item) for item in (*shared, run_selected_fetch))
    return (header + sources + "\nrun_selected_fetch(**json.loads(sys.argv[1]), transfer=_transfer_selected, "
            "target_type=SelectedTarget, action_type=ModelAction, safe_relative=_safe_relative, "
            "root_and_destination=_root_and_destination, check_deadline=_check_deadline)\n")


def run_direct_fetch(workflow, actions, *, deadline):
    """Run the same selected writer in the explicitly bound built-in interpreter."""
    import hashlib
    import json
    import subprocess
    import sys
    import time
    from dataclasses import asdict
    from pathlib import Path

    from astrid.core.generation.engine_contracts import IntegrityError

    workflow = Path(workflow).absolute()
    if workflow.suffix != ".py" or not workflow.is_file():
        raise IntegrityError("Selected direct fetch requires a bound canonical workflow")
    sidecar = workflow.with_suffix(".vibe.json")
    capsule = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
               for path in (workflow, sidecar)}
    request = {"workflow": str(workflow), "actions": [asdict(action) for action in actions],
               "capsule": capsule, "deadline": deadline if deadline is not None else time.monotonic() + 3600,
               "direct": True}
    subprocess.run([sys.executable, "-c", native_selected_fetch_program(), json.dumps(request)], check=True)

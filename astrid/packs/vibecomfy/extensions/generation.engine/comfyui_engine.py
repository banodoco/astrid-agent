"""ComfyUI contribution to generation.engine (Plan 32 T2a).

Requirements come from VibeComfy's per-workflow ReadyMetadata. Alignment and
execution use the same local run path on managed local engines and pods.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

MODES = ("align", "check", "trust")


class _ComfyUIValidationError(ValueError):
    missing: list[str]
    unpinned: bool


_WORKFLOWS: dict[Any, list[Any]] = {}


def _call_hook(hook: Any, *args: Any, check_runtime: bool | None = None, publish_source: Any = None) -> Any:
    """Call a workflow hook; one that declares an ``engine`` parameter is given the engine's facts."""
    import inspect
    parameters = inspect.signature(hook).parameters
    kwargs = {}
    if "engine" in parameters:
        from astrid.core.generation.engine_facts import comfyui_facts
        kwargs['engine'] = comfyui_facts()
    if check_runtime is not None and 'check_runtime' in parameters:
        kwargs['check_runtime'] = check_runtime
    if publish_source is not None:
        if 'publish_source' not in parameters:
            raise ValueError("entry hook does not accept managed source publication")
        kwargs['publish_source'] = publish_source
    return hook(*args, **kwargs)


def _workflows(entry: Any, inputs: Any = None) -> list[Any]:
    """The workflow(s) an entry runs: its built graph, its bundle, or an action entry's profile workflows."""
    if entry.get("workflow") is not None:
        return [entry["workflow"]]  # the already built, bound graph (no second build or mode choice)
    build = (entry.get("hooks") or {}).get("build")
    if build is not None:  # requirements() reads the built graph's rows; build is deterministic, so not cached
        return [_call_hook(build, inputs or {}, entry.get("files") or {}, _job_dir(entry))["workflow"]]
    key = (entry.get("action"), entry.get("bundle"), tuple(entry.get("requirements") or ()) if entry.get("action") else ())
    if key not in _WORKFLOWS:
        _WORKFLOWS[key] = _load_workflows(entry)
    return _WORKFLOWS[key]


def _load_workflows(entry: Any) -> list[Any]:
    from astrid.core.generation import entries
    if not entry.get("action"):
        return [entries._load_entry_workflow(entry)]
    import yaml

    from astrid.core.pack.loader import packs_root
    pack = packs_root() / entry["action"].split(".")[0]
    return [entries._load_entry_workflow({"bundle": str(pack / yaml.safe_load(
        (pack / ref).read_text(encoding="utf-8"))["workflow"])}) for ref in entry.get("requirements") or ()]


def _pinned_locks() -> dict[tuple[str, str], Any]:
    """Pinned model-lock rows by (destination, revision), across every RunPod engine."""
    from astrid.core.generation import entries
    from astrid.core.generation.engine_recipe import load_recipe_model_lock
    rows: dict[tuple[str, str], Any] = {}
    for engine in dict.fromkeys(("comfyui", *entries.runpod_engines())):
        try:
            lock = load_recipe_model_lock(engine, entries.RUNPOD_PLATFORM)
        except Exception:  # noqa: BLE001 - reported through the raised error or fallback; diagnostic at debug, never a user-facing traceback
            logging.getLogger(__name__).debug('Could not load pinned model lock for engine %s', engine, exc_info=True)
            continue
        for model in lock.models:
            rows.setdefault((model.destination, model.revision), model)
    return rows


def _key(row: Any) -> str:
    return f"{row.get('subdir') or ''}/{row['name']}".lstrip("/")


def _present(models_root: Path, row: Any) -> bool:
    path = models_root / _key(row)
    if not path.is_file():
        return False
    return row.get("size") is None or path.stat().st_size == row["size"]


class VibeComfyCommands:
    """VibeComfy's own commands, the only place a model is fetched.

    The argv shapes are checked against vibecomfy.cli.build_parser() in test_run_local.py.
    Every command takes the workflow path; prepare runs with --no-models --no-packs so that
    `vibecomfy fetch` is the only command that downloads a model, and `nodes restore` the only one
    that installs node packs. fetch skips files already on disk, so it is not passed --force.
    """

    def __init__(self, workflow: str = "", lockfile: str | None = None, *, runner: Any = None,
                 approvals: str | None = None, placement_class: str = "local", selected_fetch: Any = None) -> None:
        self.workflow, self.lockfile, self.runner = workflow, lockfile, runner
        self.approvals, self.placement_class = approvals, placement_class
        self.selected_fetch = selected_fetch

    def argv(self, step: str) -> list[str]:
        if step == "doctor":
            return ["doctor", self.workflow, "--non-interactive",
                    *(["--lockfile", self.lockfile] if self.lockfile else [])]
        if step == "prepare":
            return ["prepare", self.workflow, "--deps", "sync", "--no-models", "--no-packs", "--non-interactive"]
        if step == "nodes_restore":
            return ["nodes", "--non-interactive", "restore", *(["--lockfile", self.lockfile] if self.lockfile else []),
                    *(["--approvals", self.approvals, "--placement-class", self.placement_class] if self.approvals else [])]
        if step == "fetch":
            return ["fetch", self.workflow, "--non-interactive"]
        raise ValueError(step)

    def _run(self, step: str) -> None:
        if self.runner is not None:
            self.runner(self.argv(step))
            return
        import subprocess
        import sys
        subprocess.run([sys.executable, "-c", "import sys;from vibecomfy.cli import main;sys.exit(main(sys.argv[1:]))",
                        *self.argv(step)], check=True)

    def doctor(self) -> None:
        self._run("doctor")

    def prepare_deps_sync(self) -> None:
        self._run("prepare")

    def nodes_restore(self, nodes: Any) -> None:
        self._run("nodes_restore")

    def fetch(self, rows: Any) -> None:
        self._run("fetch")  # legacy VibeComfy argv-only command transport

    def _fetch_bound(self, actions, *, deadline):
        """Built-in transport only: the native process must agree with the explicit target."""
        import hashlib
        import json
        import subprocess
        import sys
        import time
        from dataclasses import asdict
        from astrid.core.generation.engine_contracts import IntegrityError
        from astrid.packs.vibecomfy.native_model_fetch import native_selected_fetch_program

        if self.runner is not None:
            raise IntegrityError("Selected model fetch has no bound target transport")
        workflow = Path(self.workflow).absolute()
        if workflow.suffix != ".py" or not workflow.is_file():
            raise IntegrityError("Selected direct fetch requires a bound canonical workflow")
        sidecar = workflow.with_suffix(".vibe.json")
        capsule = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
                   for path in (workflow, sidecar)}
        request = {"workflow": str(workflow), "actions": [asdict(action) for action in actions],
                   "capsule": capsule, "deadline": deadline if deadline is not None else time.monotonic() + 3600,
                   "direct": True}
        subprocess.run([sys.executable, "-c", native_selected_fetch_program(), json.dumps(request)], check=True)


def _job_dir(job: Any) -> Any:
    """The one directory build and after_outputs share: the job's job_dir, else its out."""
    return job.get("job_dir") or job.get("out")


class ComfyUIEngine:
    name = "comfyui"

    def __init__(self, commands: Any = None, models_root: Any = None, *, selected_asset_target: Any = None) -> None:
        self.commands = commands
        self.models_root = models_root
        self.selected_asset_target = selected_asset_target
        self.selected_asset_placement = "local"
        self.selected_asset_deadline = None
        self.selected_asset_observer = None
        self.selected_asset_sources = None

    def requirements(self, entry: Any, inputs: Any) -> dict[str, Any]:
        return self.workflow_requirements(_workflows(entry, inputs))

    def workflow_requirements(self, workflows: Any) -> dict[str, Any]:
        """Requirements of the already selected canonical graph(s), without rebuilding."""
        from vibecomfy.node_recipes import RECIPE_FIELDS, canonical_recipe

        models: dict[tuple[str, str | None], dict[str, Any]] = {}
        nodes: dict[str, dict[str, Any]] = {}
        base = None
        for workflow in workflows:
            metadata = workflow.metadata
            for asset in metadata.get("model_assets", []):
                row = {"name": asset["name"], "subdir": asset.get("subdir") or "", "url": asset.get("url"),
                       "sha256": asset.get("sha256"), "size": asset.get("size_bytes")}
                models.setdefault((row["subdir"], row["name"]), row)
            requirements = metadata.get("requirements") or {}
            base = base or (requirements.get("runtime") or {}).get("comfy_commit")
            refs = [*(requirements.get("custom_node_refs") or ()), *(metadata.get("custom_node_packs") or {}).values()]
            for ref in refs:
                repo, commit = ref.get("url") or ref.get("repository") or ref.get("repo"), ref.get("commit") or ref.get("revision")
                if repo:
                    declared = {key: ref[key] for key in RECIPE_FIELDS if key in ref}
                    recipe = canonical_recipe(declared)
                    row = {"repo": repo, "commit": commit, **{key: recipe[key] for key in declared}}
                    previous = nodes.get(repo)
                    if previous is not None:
                        if any(previous[key] != row[key] for key in previous.keys() & row.keys()):
                            raise _ComfyUIValidationError(f"conflicting node identity or recipe for {repo}")
                        previous.update(row)
                    else:
                        nodes[repo] = row
        if any(row["sha256"] is None or row["size"] is None for row in models.values()):
            pinned = _pinned_locks()  # a workflow that pins only a url takes digest and size from the lock
            for row in models.values():
                revision = (row["url"] or "").split("/resolve/")[-1].split("/")[0]
                model = pinned.get((f"{row['subdir']}/{row['name']}", revision))
                if model is not None:
                    row["sha256"] = row["sha256"] or model.sha256.removeprefix("sha256:")
                    row["size"] = row["size"] if row["size"] is not None else model.bytes
        extra = {"nodes": list(nodes.values())}
        self.validate_extra(extra)
        return {"engine": self.name, "base": base, "models": list(models.values()), "extra": extra}

    def validate_extra(self, extra: Any) -> None:
        """Each node is repo/commit plus optional declarative recipe fields."""
        from vibecomfy.node_recipes import RECIPE_FIELDS, canonical_recipe

        nodes = extra.get("nodes") if isinstance(extra, dict) and set(extra) == {"nodes"} else None
        if not isinstance(nodes, list) or not all(
                isinstance(node, dict) and {"repo", "commit"} <= set(node)
                and not set(node) - ({"repo", "commit"} | RECIPE_FIELDS)
                and all(isinstance(node[key], str) and node[key] for key in ("repo", "commit")) for node in nodes):
            error = _ComfyUIValidationError("comfyui extra must contain nodes with repo, commit and optional requirements_txt/pip_no_deps")
            error.unpinned = True  # a custom node ref without its repo or commit, as distinct from a loader failure
            raise error
        for node in nodes:
            canonical_recipe({key: node[key] for key in RECIPE_FIELDS if key in node})
            from vibecomfy.node_approvals import approval_record
            approval_record(node, placement_class="local")

    def align(self, manifest: Any, mode: str, *, workflow: Any = None) -> Any:
        """Align this disk to the manifest. Models arrive only through VibeComfy fetch.

        ``workflow`` is the executable job path, separate from the portable requirements manifest.
        align: restore declared nodes, fetch missing rows, then dependency preparation and diagnosis.
        check: report the missing rows; touch nothing.
        trust: accept the manifest as declared; the result is marked unverified.
        """
        if mode not in MODES:
            raise ValueError(f"align mode must be one of {MODES}, not {mode!r}")
        commands = self.commands or VibeComfyCommands(str(workflow or manifest.get("workflow", "")), manifest.get("lockfile"))
        models_root = Path(manifest.get("models_root") or self.models_root or "")
        selection = None
        direct = (isinstance(commands, VibeComfyCommands) and commands.runner is None
                  and commands.selected_fetch is None)
        if self.selected_asset_target is not None:
            options = {"allow_observed": True} if direct else {}
            selection = self.selected_asset_target.plan_models(manifest, mode, placement=self.selected_asset_placement,
                sources=self.selected_asset_sources, deadline=self.selected_asset_deadline,
                observer=self.selected_asset_observer, **options)
        if selection is not None and mode != "trust":
            missing = [row for row in manifest.get("models", []) if _key(row) in selection.missing]
        else:
            missing = [row for row in manifest.get("models", []) if not _present(models_root, row)]
        result = {"mode": mode, "missing": [_key(r) for r in missing], "fetched": [], "verified": mode != "trust"}
        if mode == "trust":
            result["status"] = "unverified"
            return result
        if mode == "check":
            result["status"] = "ready" if not missing else "missing"
            if selection is not None:
                selection.report_observed(result)
            return result
        commands.nodes_restore((manifest.get("extra") or {}).get("nodes", []))
        if selection is not None:
            selection.revalidate(self.selected_asset_target, self.selected_asset_placement, manifest, self.selected_asset_sources)
        if missing:
            if selection is not None:
                # The legacy argv/fetch(rows) interface is not a selected-write
                # capability: it may fetch the entire workflow on another host.
                transport = (lambda rows: commands._fetch_bound(rows, deadline=self.selected_asset_deadline)
                             ) if direct else getattr(commands, "selected_fetch", None)
                selection.fetch_missing(transport)
            else:
                commands.fetch(missing)
        commands.prepare_deps_sync()
        commands.doctor()
        result.update(fetched=[_key(r) for r in missing], status="ready")
        if selection is not None:
            selection.report_observed(result, require_all=True)
        return result

    def probe(self, endpoint: str, timeout: float = 5.0) -> dict[str, Any]:
        """Report whether a ComfyUI at endpoint is ready: GET /object_info must answer with a JSON object.

        Never raises: a closed port, a timeout, a non-200 or non-JSON answer is {"ready": False, "reason": ...}.
        """
        import json
        import urllib.parse
        import urllib.request

        from astrid.core.util.http import os_trust_ssl_context, request_error_host

        url = str(endpoint).rstrip("/") + "/object_info"
        try:
            context = os_trust_ssl_context() if urllib.parse.urlsplit(url).scheme == "https" else None
            with request_error_host(url), urllib.request.urlopen(
                url, timeout=timeout, context=context
            ) as response:  # noqa: S310  (caller-validated endpoint)
                info = json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001  (every failure is a clean not-ready)
            return {"ready": False, "endpoint": endpoint, "reason": f"{type(exc).__name__}: {exc}", "exception": exc}
        if not isinstance(info, dict):
            return {"ready": False, "endpoint": endpoint, "reason": "object_info is not a JSON object"}
        return {"ready": True, "endpoint": endpoint, "nodes": len(info)}

    def prepare(self, job: Any) -> Any:
        """Run the entry's optional build once (CPU, deterministic): {workflow, bindings, plan}, or None."""
        build = (job.get("hooks") or {}).get("build")
        if build is None:
            return None
        options = {}
        if job.get('publish_source') is not None:
            options['publish_source'] = job['publish_source']
        built = _call_hook(build, job.get("inputs", {}), job.get("files", {}), _job_dir(job),
                           check_runtime=bool(job.get('check_runtime', False)), **options)
        if not isinstance(built, dict) or "workflow" not in built:
            raise ValueError("build must return {'workflow': ..., 'bindings': ..., 'plan': ...}")
        from astrid.core.generation.entries import prepare_execution_bindings
        bindings = dict(built.get("bindings") or {})
        prepared = prepare_execution_bindings(built["workflow"], bindings)
        for name in prepared.keys() - bindings.keys():
            built["workflow"].set_input(name, prepared[name])
        return {**built, "bindings": prepared}

    def finish(self, job: Any, outputs: Any) -> Any:
        """Run the entry's optional after_outputs on this machine, after execute and before copy-back.

        Not VibeComfy's template finalize. A raise fails the job; the caller never swallows it.
        """
        after_outputs = (job.get("hooks") or {}).get("after_outputs")
        if after_outputs is None:
            return outputs
        return _call_hook(after_outputs, _job_dir(job), job.get("inputs", {}), job.get("files", {}), outputs)

    def dry_run(self, job: Any) -> Any:
        """Build only; nothing is aligned, started or submitted. The plan is what the caller prints."""
        built = self.prepare(job)
        return {"plan": built.get("plan") if built else None,
                "bindings": built.get("bindings") if built else None}

    def run(self, job: Any, local: Any) -> Any:
        """Build, align, start or reuse ComfyUI on this machine, submit to localhost, then finalize."""
        built = self.prepare({**job, 'check_runtime': True})
        endpoint = job.get("endpoint")
        if endpoint:  # attached: probe the caller's server, then trust it; align only when asked for
            probed = self.probe(endpoint)
            if not probed["ready"]:
                raise ValueError(f"ComfyUI at {endpoint} is not ready: {probed['reason']}") from probed.get("exception")
            if job.get("mode") == "align":
                self.align(job["manifest"], "align", workflow=job.get("workflow"))
            url = endpoint
        else:
            report = self.align(job["manifest"], job.get("mode", "align"), workflow=job.get("workflow"))
            if job.get("refuse_missing") and report.get("status") == "missing":
                error = _ComfyUIValidationError("local engine is missing declared models: " + ", ".join(report["missing"])
                                   + "; run: astrid generate align --apply --consent user_env --all")
                error.missing = report["missing"]
                raise error
            url = local.ensure_running()  # reuses a live server (attached) or starts one
        outputs = local.submit(url, built["workflow"] if built else job["workflow"])
        return self.finish(job, outputs)

    def execute(self, job: Any) -> Any:
        """Run job["workflow"] through the one local run path; files land in job["out"].

        A thin delegation to vibecomfy's run action (_run_and_settle), which is also what the
        comfyui-workflow backend reaches. Returns its manifest: {"outputs": [...], ...}.
        """
        from astrid.packs.vibecomfy.actions.run import run as run_action
        keys = ("execution_identity", "attempt_identity", "readiness_profile_path", "readiness_profile_hash",
                "comfy_url", "comfy_output_dir", "placement", "execution_request")
        return run_action._run_and_settle(
            Path(job["workflow"]), Path(job["out"]), task_identity=job.get("task_identity"),
            **{key: job[key] for key in keys if job.get(key) is not None})



ENGINE = ComfyUIEngine()

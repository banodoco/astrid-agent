"""Every default generation slot through the RunPod machine, on CPU.

Real SDK, Runtime, host and lease owner; doubles sit only at HTTP I/O. On
RunPod the job runs on the machine (Plan 32 T5): the fake pod answers the
pod-side local run (``test_remote_machine_cpu.MachineProviderHTTP``). For the
attached and local cells, a stand-in ComfyUI validates /prompt against
object_info built from VibeComfy's packaged real node schemas, fills loader
menus from its install receipt, and returns the real output keys.
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import re
import shlex
import socket
import threading
from pathlib import Path

import httpx
import pytest
import requests

from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
from astrid.core.generation import engine_recipe as _engine_recipe
from astrid.core.generation.delivery import deliver_generation
from astrid.packs.runpod import target_selection
from astrid.sdk import AstridClient, generation
from astrid.sdk.generation import GenerationFacade
from astrid.sdk.remote import RemoteAstridClient
from astrid.sdk.workspace_client import WorkspaceClient
from tests.integrations.runpod_slot_pod import PodComfy, pin_object_info, receipt_files
from tests.integrations.test_remote_machine_cpu import MachineProviderHTTP, claim_machine, serve_pod_agent
from tests.integrations.test_runpod_host_endpoint_r5 import tuple_sources  # noqa: F401  (fixture)
from tests.core.generation.test_engine_custody import session  # noqa: F401  (fixture)

from tests.helpers.generation_defaults import default_entries
from tests.integrations._pinned_source import (
    attached_comfy as _attached_comfy,
    managed_cpu_engine as _managed_local_engine,
    pinned_cpu_install,
    pinned_comfy_source,
    read_peer_events,
    write_peer_inventory,
)

_PRODUCT_LOAD_RECIPE = _engine_recipe.load_recipe
SLOT_DEFAULTS = default_entries()
pytestmark = pytest.mark.integration


@pytest.fixture
def pinned_h3_managed_install(session, monkeypatch, tmp_path, pinned_comfy_source):
    """CPU test install with every exact product source tree, no product weights."""
    from dataclasses import replace

    # The general custody fixture intentionally narrows sources. Public H3's
    # machine recipe needs all seven product source identities even though
    # its test environment and model inventory remain CPU-only.
    canonical = _PRODUCT_LOAD_RECIPE("comfyui", "linux-x86_64-cu130")
    session = (*session[:2], replace(session[2], sources=canonical.sources), *session[3:])
    with pinned_cpu_install(session, monkeypatch, tmp_path, pinned_comfy_source,
                            include_custom_sources=True, include_h3_model_inventory=True) as installed:
        yield installed


@pytest.fixture
def pinned_worker_h3_managed_install(tmp_path, pinned_comfy_source):
    """Second real CPU install for the simulated worker's path-bound receipt."""
    from tests.integrations._pinned_source import independent_pinned_cpu_install

    with independent_pinned_cpu_install(
        tmp_path / "worker-install-session", pinned_comfy_source,
        canonical_sources=_PRODUCT_LOAD_RECIPE("comfyui", "linux-x86_64-cu130").sources,
        include_custom_sources=True, include_h3_model_inventory=True,
    ) as installed:
        yield installed

SLOTS = sorted(SLOT_DEFAULTS)
PROMPTS = {("image", "t2i"): {"prompt": "A red cube on a white tabletop."},
           ("image", "edit"): {"prompt": "Make the cube blue."},
           ("audio", "tts"): {"text": "Hello from the pod."},
           ("audio", "music"): {"prompt": "A short upbeat chiptune."},
           ("audio", "sfx"): {"prompt": "Footsteps on gravel."},
           ("audio", "transcribe"): {},
           ("video", "i2v"): {"prompt": "A boat drifting on a calm lake."}}
# The i2v default has no facade slot mapping; its workflow is the entry the engine-selection test resolves.
_CAPABILITY_ENTRIES = {("video", "i2v"): ("ltx-2.3",)}
TARGET_KINDS = ("local-managed", "attached", "runpod")


def _slot_classes(slot):
    """Classes of every default workflow of a slot, from the real ready templates."""
    from astrid.core.generation import entries
    ready = entries.ready_entries()
    classes = set()
    for identifier in SLOT_DEFAULTS.get(slot, _CAPABILITY_ENTRIES.get(slot, ())):
        for row in ready:
            if identifier in (row["id"], row.get("registry_id")):
                workflow = entries._load_entry_workflow(row)
                classes |= {node.class_type for node in workflow.runtime_nodes().values()}
    return classes


def _h3_built_classes(request_path, asset_map, tmp, registry_cache):
    """Node classes of the graph h3's build picks for this request (the stand-in ComfyUI must know them)."""
    from astrid.core.generation import entries
    built = entries.build_entry(entries.find_entry("h3"), {"request": str(request_path), "asset_map": asset_map},
                                Path(tmp) / "classes-job")
    _seed_h3_manager_cache(registry_cache, built["workflow"])
    return {node.class_type for node in built["workflow"].runtime_nodes().values()}


def _seed_h3_manager_cache(cache_root, workflow):
    """Serve the graph's exact pinned Manager evidence locally in the CPU fixture."""
    from vibecomfy.registry import pack_resolver

    cache_root.mkdir(parents=True, exist_ok=True)
    pack_resolver.DEFAULT_CACHE_ROOT = cache_root
    refs = workflow.requirements.custom_node_refs
    class_map = {}
    records = []
    registry = pack_resolver._ComfyRegistryClient(cache_root=cache_root)
    referenced_classes = set()
    for row in refs:
        slug = row.get("slug")
        repository = row.get("url")
        commit = row.get("commit")
        if not all(isinstance(value, str) and value for value in (slug, repository, commit)):
            raise AssertionError("H3 graph custom-node requirement is incomplete")
        for class_name in row.get("classes", []):
            referenced_classes.add(class_name)
            class_map[class_name] = slug
            node_path = f"/comfy-nodes/{class_name}/node"
            node_record = {"node": {"id": slug, "name": slug, "latest_version": commit,
                                     "commit": commit, "repository": repository}}
            registry._cache_file(node_path, None).write_text(json.dumps(node_record, sort_keys=True))
        records.append({"title": slug, "reference": repository, "version": commit})
    for node in workflow.runtime_nodes().values():
        class_name = node.class_type
        if class_name in referenced_classes:
            continue
        node_path = f"/comfy-nodes/{class_name}/node"
        node_record = {"node": {"id": "comfy-core", "name": "Comfy Core", "latest_version": "0.30.0",
                                 "commit": "0" * 40, "repository": "https://github.com/Comfy-Org/ComfyUI"}}
        registry._cache_file(node_path, None).write_text(json.dumps(node_record, sort_keys=True))
    core_classes = {node.class_type for node in workflow.runtime_nodes().values()
                    if node.class_type not in referenced_classes}
    registry._cache_file("/nodes/comfy-core/versions", None).write_text(json.dumps(
        {"versions": [{"version": "0.30.0"}, {"version": "0.33.0"}]}, sort_keys=True))
    registry._cache_file("/nodes/comfy-core/versions/0.30.0/schema", None).write_text(
        json.dumps({"nodes": {name: {"input": {}} for name in sorted(core_classes)}}, sort_keys=True))
    manager = pack_resolver._ManagerEvidenceClient(cache_root=cache_root, client=None)
    for url, value in ((pack_resolver.MANAGER_NODE_MAP_URL, class_map),
                       (pack_resolver.MANAGER_NODE_LIST_URL, records)):
        path = manager._cache_file_for_url(url, None)
        path.write_text(json.dumps(value, sort_keys=True))
    return cache_root


def _media(kind, tmp):
    """A small real media file, so delivery and thumbnails probe real bytes."""
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / ("out.wav" if kind == "audio" else "out.mp4")
        source = (["-f", "lavfi", "-i", "sine=frequency=440:duration=1"] if kind == "audio"
                  else ["-f", "lavfi", "-i", "color=c=blue:s=64x64:r=24:d=1", "-pix_fmt", "yuv420p"])
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *source, str(path)],
                       check=True, timeout=60)
        return path.read_bytes()


class SlotPod(MachineProviderHTTP):
    """The machine fake for the runpod cells; a validating stand-in ComfyUI for attached and local cells."""

    def __init__(self, claim_path, attempts, classes):
        super().__init__(claim_path, attempts)
        self.expect_entry = None
        from astrid.core.generation import entries
        self.listed = sorted({row["id"] for row in entries.ready_entries()}
                             | {row["id"] for row in entries.contributed_entries()}  # the pod's built-in packs (h3)
                             | {value for values in SLOT_DEFAULTS.values() for value in values}
                             | {value for values in _CAPABILITY_ENTRIES.values() for value in values})
        # Each engine's own readiness gate needs its required nodes in /object_info, besides the workflow's classes.
        from astrid.core.generation import engine_recipe
        required = {node for engine in entries.runpod_engines() for node in
                    engine_recipe.load_recipe(engine, "linux-x86_64-cu130").health.required_nodes}
        self.comfy = PodComfy(set(classes) | required, self._installed_files, extra=pin_object_info())
        self._outputs = {}
        self._partial_uploads = {}
        self.worker_digests = {}

    def handle(self, request):
        """The pod agent's upload endpoint, with its size and digest verified incrementally.

        The base fake re-hashes and re-copies the whole file on every 1 MiB chunk, which makes the
        controller's source-tuple bootstrap upload (~170 MB) quadratic and longer than the test's own
        deadline. The pod agent verifies the same size and sha256; it just does so as the chunks arrive.
        """
        path = request.url.path
        if not path.startswith("/uploads/") or request.method != "PUT":
            return super().handle(request)
        meta = self.agent_jobs[path.rsplit("/", 1)[1]]
        request.read()
        self.events.append((request.method, request.url.host, path))
        partial = self._partial_uploads.setdefault(path, (bytearray(), hashlib.sha256()))
        data, digest = partial
        assert int(request.url.params["offset"]) == len(data), "an upload chunk did not continue the file"
        data += request.content
        digest.update(request.content)
        complete = len(data) == meta["size"] and digest.hexdigest() == meta["sha256"]
        if complete:
            self.files[meta["path"]] = bytes(data)
            del self._partial_uploads[path]
        encoded = json.dumps({"offset": len(data), "complete": complete}).encode()
        return httpx.Response(200, stream=httpx.ByteStream(encoded), request=request,
                              headers={"Content-Type": "application/json", "Content-Length": str(len(encoded))})

    def command(self, command):
        """The pod's D2 warm-attestation CLI, run for real on a directory standing for the pod's engine root.

        The base fake knows no ``astrid.packs.runpod.attestation observe`` command, which the claim
        sends after every install; the pod's real answer for a pod holding no stamp is the observation itself.
        """
        observe = "/opt/astrid/bin/python -m astrid.packs.runpod.attestation observe "
        if not command.startswith(observe):
            return super().command(command)
        from astrid.packs.runpod import attestation
        self.commands.append(command)
        request = json.loads(shlex.split(command)[-1])
        request.pop("seconds")
        request["root"] = str(Path(self.attempts).resolve().parent / "pod-attestation-root")
        return 0, json.dumps(attestation.observe(**request))

    def _start_generation(self, directory, detached):
        """The detached start's first step extracts the one handoff archive into the run root; the pod does so here."""
        import io
        import tarfile
        extract = re.search(r"^tar -xf (\S+) -C (\S+) \|\| exit 3$", detached, re.MULTILINE)
        assert extract, "the detached start does not extract the job-inputs archive"
        archive, root = extract[1], extract[2]
        # The controller's launch command alone binds the job the pod runs (it exports the job's digest).
        pinned = re.search(r"^export ASTRID_MACHINE_JOB_SHA256=([0-9a-f]{64})$", detached, re.MULTILINE)
        assert pinned, "the detached start does not bind the uploaded job to the controller's digest"
        self.worker_digests[root.rstrip("/")] = pinned[1]
        with tarfile.open(fileobj=io.BytesIO(self.files.pop(archive))) as handoff:
            for member in handoff.getmembers():
                if member.isreg():
                    self.files[f"{root}/{member.name}"] = handoff.extractfile(member).read()
        super()._start_generation(directory, detached)

    def _exit(self, directory, code, stdout):
        """A generation job's last step on the pod builds its return archive; run that real script on its run root."""
        super()._exit(directory, code, stdout)
        job = self.detached.get(directory)
        if job is None:
            return
        import subprocess
        import sys
        import tempfile
        from astrid.packs.runpod import remote_placement
        root = job["root"]
        self.files[f"{root}/{remote_placement.REPORT_NAME}"] = stdout
        with tempfile.TemporaryDirectory() as scratch:
            for path, data in self.files.items():
                if path.startswith(root + "/"):
                    target = Path(scratch) / path[len(root) + 1:]
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
            subprocess.run([sys.executable, "-c", remote_placement._RETURN_ARCHIVE_SCRIPT, scratch], check=True, timeout=60)
            self.files[f"{root}/{remote_placement.RETURN_ARCHIVE_NAME}"] = (
                Path(scratch) / remote_placement.RETURN_ARCHIVE_NAME).read_bytes()

    def _installed_files(self):
        files = []
        for engine, receipt in self.receipts.items():
            if f"/root/astrid/engines/{engine}/.astrid-engine/install.json" in self.files:
                files += receipt_files(receipt)
        return files

    def output_for(self, job):
        mode = job.get("mode")
        kind = "image" if mode in {"t2i", "edit"} else "audio" if mode in {"tts", "music", "sfx"} else "video"
        if kind == "image":
            return "cpu.png", self.image, "image/png"
        if kind not in self._outputs:
            self._outputs[kind] = _media(kind, None)
        return (("cpu.wav", self._outputs[kind], "audio/wav") if kind == "audio"
                else ("cpu.mp4", self._outputs[kind], "video/mp4"))


@contextlib.contextmanager
def _managed_local_engine_on(provider, installed, monkeypatch, receipts):
    """The managed local target on a given CPU install, as ``managed_cpu_engine`` sets it up on its own.

    H3 admits its capability table against the engine's product source pins, which the narrowed
    install ``managed_cpu_engine`` builds does not hold; the video cells bring the install that does.
    """
    from astrid.core.generation.engine_local_server import ensure_local_engine_server
    from tests.integrations._pinned_source import _sparse_model_inventory, owned_cpu_peer

    _sparse_model_inventory(provider, installed, monkeypatch)
    with owned_cpu_peer(provider, installed, monkeypatch, extra_files=receipts) as records:
        ensure_local_engine_server("comfyui")
        yield records
        read_peer_events(provider, records)


@contextlib.contextmanager
def _drive(slot, tmp_path, monkeypatch, real_runtime, tuple_sources, extra_classes=(), call=None,
           machine_identity=False, target_kind="runpod", h3_output=False, trusted_inventory=False,
           execute_uploaded_job=False, pinned_install=None, managed_install=None):
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "machine"))
    monkeypatch.setattr('astrid.packs.runpod.managed_sources.ensure_managed_sources', lambda: Path(tuple_sources))
    import subprocess
    def pins():
        # The installed release manifest does not exist on a source checkout; pin each bootstrap
        # source to the HEAD of the shared clean source tuple the journey already ships.
        head = lambda name: subprocess.check_output(
            ["git", "-C", str(Path(tuple_sources) / "src" / name), "rev-parse", "HEAD"], text=True).strip()
        return {f"src/{name}": (f"https://example.invalid/{name}", head(name))
                for name in ("astrid-agent", "astrid-runtime", "runpod-lifecycle", "VibeComfy")}
    monkeypatch.setattr('astrid.packs.runpod.managed_sources._pins', pins)
    preferences = {"provider_account_ref": "cpu-fixture", "gpu_types": ["CPU fixture GPU"],
        "image": "runpod/base:1.0.3-dev-fix-pytorch-version-verification-cuda1300-ubuntu2404"
                 "@sha256:24795acee5856a3e6d383e879ccdd53edd25d24ea38d0edab5a1d3718ea385e6",
        "volume": {"id": None, "name": None, "size_gb": 0, "mount_path": "/workspace"},
        "idle_timeout_seconds": 1800,
        "credential_ref": "env:RUNPOD_RUNPOD_FAKE_CREDENTIAL", "budget_cap_usd": 2.0}
    claim_path = target_selection.canonical_claim_path("cpu-fixture")
    monkeypatch.setenv("ASTRID_MACHINE_POLL_SECONDS", "0.05")
    provider = SlotPod(claim_path, tmp_path / "attempts", _slot_classes(slot) | set(extra_classes))
    provider.comfy.h3_output = h3_output
    if execute_uploaded_job:
        assert pinned_install is not None

        def execute_job(remote_root, uploaded_job):
            import tempfile
            import os
            import subprocess
            import sys

            with tempfile.TemporaryDirectory(prefix="public-machine-job-", dir=tmp_path) as temporary:
                scratch = Path(temporary)
                root = Path(temporary) / "remote"
                root.mkdir()
                for remote_path, payload in provider.files.items():
                    prefix = remote_root.rstrip("/") + "/"
                    if not remote_path.startswith(prefix):
                        continue
                    relative = Path(remote_path[len(prefix):])
                    if relative.is_absolute() or ".." in relative.parts:
                        raise AssertionError("provider fixture received an unsafe uploaded path")
                    target = root / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(payload)
                local_job = root / "job.json"
                job_data = json.loads(local_job.read_text())

                def localize(value):
                    if isinstance(value, str) and value.startswith(prefix):
                        return str(root / value[len(prefix):])
                    if isinstance(value, list):
                        return [localize(item) for item in value]
                    if isinstance(value, dict):
                        # The admitted inputs' digests are keyed by their paths.
                        return {localize(key): localize(item) for key, item in value.items()}
                    return value

                from astrid.core.execution.machine_run import MachineJob
                assert provider.worker_digests[remote_root.rstrip("/")] == MachineJob.worker_digest(job_data), (
                    "the uploaded job is not the one the controller pinned")
                job_data = localize(job_data)
                local_job.write_text(json.dumps(job_data))
                local_out = Path(scratch) / "out"
                result_path = Path(scratch) / "local-job-result.json"
                recipe_path = Path(scratch) / "cpu-test-recipe.pickle"
                import pickle
                with recipe_path.open("wb") as stream:
                    pickle.dump(pinned_install[2], stream)
                runtime_observation = tmp_path / "public-local-job-runtime.json"
                runtime_error = tmp_path / "public-local-job-error.txt"
                source = (
                    "import hashlib,json,os,pickle,socket,sys; from pathlib import Path; "
                    "import astrid.core.generation.engine_recipe as er; "
                    "import astrid.core.generation.engine_facts as ef; "
                    "from astrid.core.generation.local_job import run_job; "
                    "from astrid.core.generation.engine_local_endpoint import record_engine_root; "
                    "test_recipe=pickle.load(open(sys.argv[5],'rb')); "
                    "er.load_recipe=lambda engine,platform,**kwargs:test_recipe; "
                    "original_read_ref=er._read_ref; test_root=Path(os.environ['ASTRID_ENGINE_ROOT']); "
                    "exec('def read_ref(ref, **kwargs):\\n"
                    "    if ref.path.startswith(\"cpu-fixture/\"):\\n"
                    "        path=test_root/ref.path; data=path.read_bytes();\\n"
                    "        assert hashlib.sha256(data).hexdigest()==ref.sha256; return path,data\\n"
                    "    return original_read_ref(ref, **kwargs)'); "
                    "er._read_ref=read_ref; "
                    # The engine helper runs in its own interpreter (engine_execution's helper prefix), which
                    # resolves the recipe afresh. As the install fixture does in its own process, run it
                    # behind the install's bootstrap so it resolves the same CPU recipe as this job.
                    "from dataclasses import replace; "
                    "from astrid.core.generation.engine_execution import LocalLinuxExecutionContext as Local; "
                    "exec('def patch_run():\\n"
                    "    original_run=Local.run\\n"
                    "    def run(self,request):\\n"
                    "        if request.argv[:4]==(\"python3\",\"-I\",\"-m\",\"astrid.core.generation.engine_runner_target\"):\\n"
                    "            code=Path(sys.argv[6]).read_text()+chr(10)+\"from astrid.core.generation.engine_runner_target import main\"+chr(10)+\"raise SystemExit(main())\"\\n"
                    "            request=replace(request,argv=(sys.executable,\"-c\",code,*request.argv[4:]))\\n"
                    "        return original_run(self,request)\\n"
                    "    Local.run=run'); patch_run(); "
                    "from astrid.core.generation import model_downloader as md,model_root as mr; "
                    "exec('def install_sparse_model_view():\\n"
                    "    models=er.load_model_lock(test_recipe.models_lock).models; sizes={}; root=test_root/\"models\"\\n"
                    "    for model in models:\\n"
                    "        path=root/model.destination; path.parent.mkdir(parents=True,exist_ok=True)\\n"
                    "        with path.open(\"wb\") as stream: stream.truncate(model.bytes)\\n"
                    "        sizes[str(path)]=(model.bytes,model.sha256)\\n"
                    "    old_digest=md._digest; old_file_sha=mr._file_sha256\\n"
                    "    md._digest=lambda path,**kwargs:sizes.get(str(path)) or old_digest(path,**kwargs)\\n"
                    "    mr._file_sha256=lambda path:\"sha256:\"+sizes[str(path)][1] if str(path) in sizes else old_file_sha(path)\\n"
                    "'); install_sparse_model_view(); "
                    "record_engine_root('comfyui',os.environ['ASTRID_ENGINE_ROOT']); "
                    "recipe=er.load_recipe('comfyui','linux-x86_64-cu130'); "
                    "facts=ef.comfyui_facts(); pins=facts.custom_node_sources(); "
                    "Path(sys.argv[4]).write_text(json.dumps({'local_job':sys.modules['astrid.core.generation.local_job'].__file__,"
                    "'engine_recipe':er.__file__,'custom_node_sources':{k:{'repository':v.repository,'revision':v.revision} "
                    "for k,v in pins.items()},'recipe_sources':[{'name':x.name,'path':x.relative_path,"
                    "'repository':x.pin.repository,'revision':x.pin.revision} for x in recipe.sources]})); "
                    "orig=socket.socket.connect; info=socket.getaddrinfo; "
                    "socket.getaddrinfo=lambda host,port,*a,**kw: (info(host,port,*a,**kw) "
                    "if host in ('127.0.0.1','localhost','::1') else (_ for _ in ()).throw(RuntimeError('network disabled'))); "
                    # The engine helper runs through the owned engine service, which the worker reaches over
                    # its local unix socket; every inet address other than loopback stays refused.
                    "socket.socket.connect=lambda self,address: (orig(self,address) if self.family==socket.AF_UNIX or "
                    "isinstance(address,tuple) and address[0] in ('127.0.0.1','localhost','::1') "
                    "else (_ for _ in ()).throw(RuntimeError('network disabled'))); "
                    "p=Path(sys.argv[1]); j=json.loads(p.read_text()); "
                    "r=run_job(j.get('entry') or 'workflow',p,Path(sys.argv[2]),"
                    "mode=j.get('mode'),align=j.get('align')); "
                    "Path(sys.argv[3]).write_text(json.dumps(r))"
                )
                child_env = os.environ.copy()
                child_env["HOME"] = str(Path(temporary) / "home")
                # The pod reads the job at its own paths; this stand-in reads it at the same files
                # moved under its scratch root, so its launch binds that translation of the verified job.
                child_env[MachineJob.WORKER_DIGEST_ENV] = MachineJob.worker_digest(job_data)
                try:
                    subprocess.run([sys.executable, "-c", source, str(local_job), str(local_out),
                                    str(result_path), str(runtime_observation), str(recipe_path),
                                    str(pinned_install[5])],
                                   cwd=Path(__file__).resolve().parents[2], env=child_env,
                                   check=True, timeout=600, capture_output=True, text=True)
                except subprocess.CalledProcessError as exc:
                    runtime_error.write_text((exc.stderr or "")[-8192:])
                    raise
                result = json.loads(result_path.read_text())
                if not isinstance(result, dict) or result.get("kind") != "vibecomfy.run.managed":
                    raise AssertionError("real local_job did not return its managed result manifest")
                tree = {}
                for path in local_out.rglob("*"):
                    if path.is_symlink():
                        raise AssertionError("real local_job output contains a symlink")
                    if path.is_file():
                        tree[path.relative_to(local_out).as_posix()] = path.read_bytes()
                provider.actual_job_result = {
                    "kind": result.get("kind"),
                    "managed_generation_result_path": result.get("managed_generation_result_path"),
                    "output_rows": [{key: row.get(key) for key in ("name", "role", "output_port")}
                                    for row in result.get("outputs", []) if isinstance(row, dict)],
                }
                (tmp_path / "public-local-job-result-summary.json").write_text(
                    json.dumps(provider.actual_job_result, sort_keys=True))
                result_summary = {"status": "succeeded", "manifest": "out/manifest.json"}
            provider.actual_job_cleanup = not Path(temporary).exists()
            return result_summary, tree

        provider.execute_uploaded_job = execute_job
    send, send_requests, connect = httpx.Client.send, requests.Session.send, socket.socket.connect
    local = {"127.0.0.1", "localhost", "::1"}
    def respond(request):
        try:
            return provider.handle(request)
        except Exception as error:
            (tmp_path / "provider-http-failure.json").write_text(json.dumps({
                "type": type(error).__name__, "message": str(error)[:1000],
                "request": {"method": request.method, "host": request.url.host,
                            "path": request.url.path}}))
            raise
    def http_send(client, request, **kwargs):
        if request.url.host in local:
            return send(client, request, **kwargs)
        response = respond(request)
        if not kwargs.get("stream"):
            response.read()
        return response
    def requests_send(session, request, **kwargs):
        if httpx.URL(request.url).host in local:
            return send_requests(session, request, **kwargs)
        response = respond(httpx.Request(request.method, request.url, headers=request.headers, content=request.body))
        result = requests.Response()
        result.status_code, result._content = response.status_code, response.read()
        return result
    def local_connect(sock, address):
        assert not isinstance(address, tuple) or address[0] in local
        return connect(sock, address)
    monkeypatch.setattr(httpx.Client, "send", http_send)
    monkeypatch.setattr(requests.Session, "send", requests_send)
    monkeypatch.setattr(socket.socket, "connect", local_connect)
    agent_server = serve_pod_agent(provider, monkeypatch) if target_kind == "runpod" else None

    from astrid.core.execution._child_bridge import ChildBridgeError, HostChildBridge
    dispatch = HostChildBridge.dispatch
    def observe_dispatch(bridge, request):
        try:
            return dispatch(bridge, request)
        except Exception as exc:
            provider.bridge_rejections.append(str(exc) if isinstance(exc, ChildBridgeError) else type(exc).__name__)
            raise
    provider.bridge_rejections = []
    monkeypatch.setattr(HostChildBridge, "dispatch", observe_dispatch)
    daemon = real_runtime()
    worker_token = daemon.worker_token
    if machine_identity:
        # H3's delegated child needs the ordinary host's credential-verified machine identity
        # (test-owned Runtime state, as in the retained-endpoint H3 journey).
        import hashlib
        from runtime_protocol.daemon import WORKER_SCOPES
        worker_token, _ = daemon.credentials.provision('astrid-pack-host', list(WORKER_SCOPES), rotate=True,
            metadata={'execution_binding': {'actual': {'kind': 'machine', 'id': 'slot-path-test-machine'},
                'executor_incarnation': 'slot-path-test', 'verification': {'method': 'credential_claim',
                    'verified': True, 'evidence_digest': 'sha256:' + hashlib.sha256(b'test-machine').hexdigest()}}})
    owner = WorkspaceClient(daemon.endpoint, daemon.token)
    client = AstridClient(remote=RemoteAstridClient(owner))
    # Preferences live in the Runtime's generation settings document; seed them through the same
    # connection the facade reads (describe/generate are handed this client).
    target_selection.save_runpod_preferences(preferences, client=client)
    project = client.projects.create(name="CPU RunPod", slug="cpu-runpod", idempotency_key="project")
    assert project.ok, project.error
    project_id = project.data["project_id"]
    owner.select_project(project_id, idempotency_key="select")
    invoke = client.invoke_result
    def bounded(capability, **kwargs):
        kwargs.setdefault("timeout_seconds", 600)
        return invoke(capability, **kwargs)
    client.invoke_result = bounded
    packs = Path(__file__).resolve().parents[2] / "astrid" / "packs"
    # RunPod cells submit one job at a time. Spare 20ms claim loops compete
    # with source preparation; the attached/local cells retain their slots.
    concurrency = 1 if target_kind == "runpod" else 4
    host = GenericPackHost(pack_roots=[packs / "vibecomfy", packs / "h3_av", packs / "runpod"],
        client=RuntimeProtocolClient(daemon.endpoint, worker_token), max_concurrency=concurrency, attempt_base=tmp_path / "attempts",
        credential_source={"RUNPOD_RUNPOD_FAKE_CREDENTIAL": "synthetic-only"})
    host.discover()
    host.preflight()
    host.register()
    worker = threading.Thread(target=host.run, kwargs={"poll_seconds": 0.02}, daemon=True)
    worker.start()
    try:
        with contextlib.ExitStack() as stack:
            try:
                managed_records = None
                if target_kind == "runpod":
                    if execute_uploaded_job:
                        from tests.integrations._pinned_source import owned_cpu_peer
                        stack.enter_context(owned_cpu_peer(provider, pinned_install, monkeypatch))
                        from astrid.core.generation.engine_local_server import ensure_local_engine_server
                        worker_root = Path(pinned_install[3]).resolve()
                        assert Path(os.environ["ASTRID_ENGINE_ROOT"]).resolve() == worker_root
                        # `owned_cpu_peer` stops the install fixture's starter before
                        # replacing tiny_http.py with the test peer. Re-establish the
                        # supervised owner on this worker-only root, as the managed
                        # CPU engine harness does, before the uploaded job prepares. The caller restored
                        # the canonical recipe for the controller build; this install's receipt is bound
                        # to the recipe it was installed from, so the owner is established under that one.
                        with monkeypatch.context() as installed_recipe:
                            installed_recipe.setattr(_engine_recipe, "load_recipe",
                                                     lambda engine, platform, **kwargs: pinned_install[2])
                            ensure_local_engine_server("comfyui")
                    setup = client.invoke_result("runpod.setup", kind="action", project=None,
                        inputs={"placement_policy": json.dumps({"kind": "runpod", "engine": "comfyui", "preferences": preferences})},
                        wait=True, timeout_seconds=90, poll_seconds=0.02, read_managed_outputs=False)
                    assert setup.ok
                    claim_machine(client)
                    controls = dict(placement="runpod", client=client, project=project_id, wait=True)
                elif target_kind == "attached":
                    # A human's ComfyUI already holds the models its engines' install receipts list (as a
                    # provisioned pod does after its install); the RunPod setup never ran against it.
                    from astrid.core.generation import entries
                    files = [path for engine in dict.fromkeys(("comfyui", *entries.runpod_engines()))
                             for path in receipt_files(provider._receipt_for(engine))]
                    provider.comfy.installed_files = lambda: files
                    url = stack.enter_context(_attached_comfy(provider.comfy))
                    controls = dict(placement=url, client=client, project=project_id, wait=True)
                else:
                    # The owned peer's loader menus are filled in place the first time ComfyUI is asked, and a
                    # menu emptied then (by an inventory naming no file of it) stays empty. Like the pod and the
                    # attached ComfyUI, the peer must list what its engines' install receipts list from the start.
                    from astrid.core.generation import entries
                    from tests.integrations import _pinned_source
                    receipts = [path for engine in dict.fromkeys(("comfyui", *entries.runpod_engines()))
                                for path in receipt_files(provider._receipt_for(engine))]
                    if managed_install is not None:
                        managed_records = stack.enter_context(
                            _managed_local_engine_on(provider, managed_install, monkeypatch, receipts))
                    else:
                        monkeypatch.setattr(_pinned_source, "owned_cpu_peer",
                                            functools.partial(_pinned_source.owned_cpu_peer, extra_files=receipts))
                        managed_records = stack.enter_context(_managed_local_engine(provider, tmp_path, monkeypatch))
                    controls = dict(placement="managed", client=client, project=project_id, wait=True)
                if trusted_inventory:
                    # Trust exercises execution with unverified declarations, rather than real weights.
                    # Give the stand-in ComfyUI its declared loader names so /prompt can execute;
                    # focused trust tests separately cover an incomplete advertised inventory.
                    from astrid.core.generation import entries
                    from vibecomfy.model_assets import _referenced_model_values
                    declared = []
                    for identifier in SLOT_DEFAULTS[slot]:
                        workflow = entries._load_entry_workflow(entries.find_entry(identifier))
                        for reference in _referenced_model_values(workflow):
                            declared.extend((reference['value'], reference['subdir'] + '/' + reference['value']))
                    installed = provider.comfy.installed_files
                    provider.comfy.installed_files = lambda: [*installed(), *declared]
                    if managed_records is not None:
                        write_peer_inventory(provider, managed_records)
                result = call(GenerationFacade(), controls, tmp_path)
                if managed_records is not None:
                    read_peer_events(provider, managed_records)
                yield client, project_id, provider, result
            finally:
                (tmp_path / "provider-http-events.json").write_text(json.dumps(
                    {"events": provider.events, "commands": provider.commands,
                     "rejections": provider.comfy.rejections, "bridge_rejections": provider.bridge_rejections}, indent=1, default=str))
                executor = getattr(provider, "execution_executor", None)
                if executor is not None:
                    executor.shutdown(wait=True, cancel_futures=True)
                # The stand-ins (an attached ComfyUI, the pod, the owned CPU peer) outlive the host,
                # as a human's ComfyUI does. An attempt publishes its result before its finally
                # releases the managed session, so shutdown can find that session still current;
                # it fences the adapter and repeats the scoped prompt cancellation, which the
                # endpoint must still answer.
                host._shutdown.set()
                worker.join(timeout=35)
                host.shutdown()
    finally:
        daemon.stop()
        if agent_server is not None:
            agent_server.shutdown()
            agent_server.server_close()


# The sound-effects case needs real Foley weights (hunyuanvideo_foley_xl.pth,
# vae_128d_48k.pth); the CPU harness keeps none, so it is gpu-marked (Plan 34). Plan 33's U3
# removed the refusal: the case now reaches the pod and fails only on those missing weights.
_WEIGHTS = "needs real model weights, which the CPU harness keeps none of (Plan 34)"
_SLOT_PARAMS = [
    pytest.param(slot, marks=pytest.mark.gpu) if slot == ("audio", "sfx") else slot
    for slot in SLOTS
]


@pytest.mark.parametrize("slot", _SLOT_PARAMS, ids=lambda slot: "/".join(slot))
def test_default_slot_through_the_runpod_machine(slot, tmp_path, monkeypatch, real_runtime, tuple_sources):
    modality, mode = slot
    def call(facade, controls, tmp):
        inputs = dict(PROMPTS[slot])
        if modality == "image" and mode == "edit":
            source = tmp / "source.png"
            from PIL import Image
            Image.new("RGB", (64, 64), (200, 30, 30)).save(source)
            inputs["image"] = str(source)
        if slot == ("audio", "transcribe"):
            import wave
            source = tmp / "source.wav"
            with wave.open(str(source), "wb") as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(16000)
                audio.writeframes(b"\0\0" * 16000)
            inputs["audio_ref"] = str(source)
        if slot == ("audio", "sfx"):
            import subprocess
            video = tmp / "source.mp4"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                            "color=c=blue:s=256x144:r=24:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)],
                           check=True, timeout=60)
            inputs["video_ref"] = str(video)
        method = facade.image if modality == "image" else facade.audio
        return method(mode=mode, **controls, **inputs)
    with _drive(slot, tmp_path, monkeypatch, real_runtime, tuple_sources, call=call) as (client, project_id, provider, result):
        assert result.ok, json.dumps(result.to_dict(), default=str)[:4000]
        delivered = deliver_generation(result, client=client, out=tmp_path / "delivered", project=project_id)
        assert delivered, "nothing was delivered"
        _assert_ran_on_the_machine(provider)
        task = client.tasks.show(result.task_id)
        assert task.ok and task.data["state"] == "succeeded"
        if slot in {("audio", "sfx"), ("image", "edit")}:
            # Media inputs ship inside the job directory; nothing is uploaded to a pod ComfyUI.
            assert "managed_assets" in provider.generations[0]["execution"], provider.generations[0]["execution"]


H3_REQUEST = Path(__file__).resolve().parents[1] / "fixtures" / "h3_cpu" / "request.v2.json"


def _h3_request(tmp_path, *, prompt_suffix="", asset_id=None):
    """The shared request fixture as request v2 accepts it, and where it was written.

    The fixture still carries the retired top-level ``continuation`` switch (other consumers delete it
    themselves); request v2 now refuses it, so each consumer sends its own copy without it.
    """
    request = json.loads(H3_REQUEST.read_text())
    del request["continuation"]
    request["prompt"] += prompt_suffix
    if asset_id is not None:
        request["media"][0]["asset"]["id"] = asset_id
    path = tmp_path / H3_REQUEST.name
    path.write_text(json.dumps(request))
    return request, path


# Slow on purpose: measured about 327 s on hosted Lanes; the suite default is 120 s.
@pytest.mark.timeout(600)
def test_h3_av_through_the_runpod_machine(tmp_path, monkeypatch, real_runtime, tuple_sources,
                                          pinned_h3_managed_install, pinned_worker_h3_managed_install):
    """The Matrix continuation request (57 frames, 24 fps, 1024x576 source) through the host bind."""
    import hashlib
    import subprocess
    source = tmp_path / "source.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "color=c=blue:s=1024x576:r=24", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-frames:v", "57", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                    str(source)], check=True, timeout=120)
    request, request_path = _h3_request(tmp_path, prompt_suffix=" reference https://example.com/a?q=1", asset_id="source")
    # The CPU install retains every product source pin and a full H3 declared
    # model inventory; only model bytes and the full inference environment are
    # omitted. Restore the canonical graph recipe for the controller build.
    monkeypatch.setattr(_engine_recipe, "load_recipe", _PRODUCT_LOAD_RECIPE)
    registry_cache = tmp_path / "vibecomfy-registry-cache"
    monkeypatch.setenv("VIBECOMFY_REGISTRY_CACHE", str(registry_cache))
    assets = tmp_path / "assets.json"
    assets.write_text(json.dumps({"source": str(source)}))
    h3_classes = set(json.loads((Path(__file__).resolve().parents[1]
                                 / "fixtures/h3_cpu/object_info_h3_runpod_graph_closure.json").read_text()))
    h3_classes |= _h3_built_classes(request_path, json.loads(assets.read_text()), tmp_path, registry_cache)
    def call(facade, controls, tmp):
        return facade.video(entry="h3", request=str(request_path), asset_map=str(assets), **controls)
    receipt_schema = {}

    def observe_prepare(self, output_root, task, *, preparation=None):
        manifest_path = Path(output_root) / "manifest.json"
        if manifest_path.is_file():
            value = json.loads(manifest_path.read_text())
            rows = value.get("outputs") or []
            receipt_schema.update({
                "manifest_exists": True,
                "managed_envelope_present": isinstance(value.get("managed_generation_result"), dict),
                "output_rows": [{key: row.get(key) for key in ("name", "role", "output_port")}
                                for row in rows if isinstance(row, dict)],
                "result_manifest_file_exists": any(
                    row.get("name") == "result_manifest" and (Path(output_root) / row.get("path", "")).is_file()
                    for row in rows if isinstance(row, dict)),
            })
        else:
            receipt_schema["manifest_exists"] = False
        return original_prepare(self, output_root, task, preparation=preparation)

    original_prepare = GenericPackHost._prepare_producer_evidence
    monkeypatch.setattr(GenericPackHost, "_prepare_producer_evidence", observe_prepare)
    harvested_schema = []
    original_typed_outputs = GenericPackHost._typed_outputs

    def observe_typed_outputs(self, record, descriptors, *args, **kwargs):
        if record.id == "vibecomfy.run":
            harvested_schema.extend({key: row.get(key) for key in ("name", "role", "filename", "output_port")}
                                    for row in descriptors if isinstance(row, dict))
        return original_typed_outputs(self, record, descriptors, *args, **kwargs)

    monkeypatch.setattr(GenericPackHost, "_typed_outputs", observe_typed_outputs)
    assert Path(pinned_worker_h3_managed_install[3]).resolve() != Path(
        pinned_h3_managed_install[3]).resolve()
    with _drive(("video", "h3"), tmp_path, monkeypatch, real_runtime, tuple_sources,
                extra_classes=h3_classes, call=call, machine_identity=True, execute_uploaded_job=True,
                pinned_install=pinned_worker_h3_managed_install) as (client, project_id, provider, result):
        (tmp_path / "public-facade-result-summary.json").write_text(json.dumps({
            "ok": result.ok, "task_id": result.task_id, "kernel_attempt_id": result.kernel_attempt_id,
            "run_dir": result.run_dir, "image_paths": result.image_paths,
            "manifest_keys": sorted(result.manifest) if isinstance(result.manifest, dict) else None,
            "manifest_outputs": (result.manifest or {}).get("outputs") if isinstance(result.manifest, dict) else None,
        }, sort_keys=True, default=str))
        assert result.ok, json.dumps(result.to_dict(), default=str)[:4000]
        delivered = deliver_generation(result, client=client, out=tmp_path / "delivered", project=project_id)
        assert delivered, "nothing was delivered"
        _assert_ran_on_the_machine(provider)
        task = client.tasks.show(result.task_id)
        assert task.data["state"] == "succeeded"
        # Runtime's task-show projection omits auxiliary output associations;
        # read the authoritative settled association through its public API.
        output_result = client.tasks.list_managed_outputs(result.task_id)
        assert output_result.ok
        output_rows = (output_result.data.get("items", output_result.data)
                       if isinstance(output_result.data, dict) else output_result.data)
        if isinstance(output_rows, list) and len(output_rows) == 2 and isinstance(output_rows[0], list):
            output_rows = output_rows[0]
        manifests = [row for row in output_rows if isinstance(row, dict)
                     and row.get("output_port") == "result_manifest" and row.get("role") == "manifest"]
        assert len(manifests) == 1, [{"keys": sorted(row), "port": row.get("output_port"),
                                     "role": row.get("role"), "name": row.get("name"),
                                     "filename": row.get("filename")}
                                    for row in output_rows if isinstance(row, dict)] + [
                                        {"harvested_schema": harvested_schema},
                                        {"host_receipt_schema": receipt_schema},
                                        {"actual_job": provider.actual_job_result}]
        association = manifests[0]
        assert association["attempt_id"] == result.kernel_attempt_id
        primary_rows = [row for row in output_rows if isinstance(row, dict) and row.get("role") == "result"
                        and row.get("is_primary")]
        assert len(primary_rows) == 1
        manifest_ref = association["object_id"]
        stored = client.get_object(manifest_ref)
        assert stored.ok and isinstance(stored.data, bytes)
        assert "sha256:" + hashlib.sha256(stored.data).hexdigest() == manifest_ref
        envelope = json.loads(stored.data)
        receipt = envelope["evidence"]["producer"]["workflow_hook_evidence"]
        assert receipt == result.manifest["_producer_hook_evidence"]
        view = receipt["value"]["view"]
        assert view["references"] == []
        assert view["prompt"] == request["prompt"]
        assert receipt["authority"]["primary_output_sha256"] == primary_rows[0]["digest"].removeprefix("sha256:")
        assert view["providers"]
        assert "/tmp/" not in json.dumps(view)
        assert result.run_dir is None and not result.image_paths
        assert provider.actual_job_result["kind"] == "vibecomfy.run.managed"
        assert provider.actual_job_result["managed_generation_result_path"].endswith("managed-generation-result.json")
        assert provider.actual_job_cleanup


def _assert_ran_on_the_machine(provider):
    """Plan 32 T5: the job ran on the pod; the controller never reached a pod engine."""
    assert provider.generations, "no generation job ran on the machine"
    assert not any("/engines/" in str(event) or "/engine-proxy" in str(event) for event in provider.events)
    assert not provider.comfy.prompts and not provider.comfy.views


VOICE_CHILD = '''
import json, sys
from pathlib import Path
url, work, template = sys.argv[1:]
work = Path(work)
workflow = work / "voice.json"
workflow.write_text(json.dumps({"template_id": template, "bindings": {}}))
from astrid.packs.vibecomfy.actions.run import run as action
raise SystemExit(action.main(["run", str(workflow), "--comfy-url", url, "--out", str(work / "outputs"),
    "--task-identity", "voice-task", "--attempt-identity", "voice-attempt",
    "--workflow-inputs", json.dumps({"text": "Hello from the managed target."})]))
'''


def test_local_managed_voice(tmp_path, monkeypatch, tuple_sources):
    """The managed local target (as in the installed Qwen child path) for the voice default's real template."""
    import http.server
    import subprocess
    import sys
    pod = SlotPod(tmp_path / "claim.json", tmp_path / "attempts", _slot_classes(("audio", "tts")))
    # The managed target's inventory is the stand-in pod's install receipt; the controller keeps no model files.
    pod.receipts["comfyui"] = pod._receipt_for("comfyui")
    pod.files["/root/astrid/engines/comfyui/.astrid-engine/install.json"] = b"{}"
    comfy = pod.comfy
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def _send(self, status, data, mime="application/json"):
            body = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(status); self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        def do_GET(self):
            path = self.path
            if path.startswith("/object_info"): return self._send(200, comfy.object_info())
            if path.startswith("/system_stats"): return self._send(200, {"system": {"os": "linux"}})
            if path.startswith("/queue"): return self._send(200, {"queue_running": [], "queue_pending": []})
            if path.startswith("/history"):
                tail = path.partition("/history/")[2]
                history = getattr(comfy, "history", {})
                return self._send(200, {tail: history[tail]} if tail in history else {} if tail else history)
            if path.startswith("/view"):
                from urllib.parse import parse_qs, urlsplit
                name = parse_qs(urlsplit(path).query)["filename"][0]
                comfy.views.append(name)
                data, mime = comfy.outputs[name]
                return self._send(200, data, mime)
            self._send(404, {})
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.path == "/prompt":
                status, payload = comfy.submit(json.loads(body))
                return self._send(status, payload)
            self._send(404, {})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        work = tmp_path / "work"
        work.mkdir()
        result = subprocess.run([sys.executable, "-c", VOICE_CHILD, f"http://127.0.0.1:{server.server_port}",
                                 str(work), "audio/qwen3_tts_custom_voice"],
                                capture_output=True, text=True, timeout=300, env={**os.environ, "VIBECOMFY_HEADLESS": "1"})
    finally:
        server.shutdown()
    # T1 characterization: flips in T4 (the managed local run path)
    assert result.returncode == 1 and "workflow-local model is not present locally: config.json" in result.stdout + result.stderr
    return


# One case per generation capability, each on every target kind. The runpod cells
# repeat the slot and h3 cases above through the same drive. Checked alignment
# characterizes remaining inventory gaps; trust cells prove the execution path
# for audio defaults without claiming that CPU fixtures verify real weights.
CAPABILITIES = [("image", "t2i"), ("image", "edit"), ("audio", "tts"), ("audio", "music"),
                ("audio", "sfx"), ("video", "i2v"), ("video", "h3")]
# Checked-alignment refusals: (exception type or "result", message, remaining owner).
# These are inventory/weight limitations, rather than unfinished placement work.
_RED = {
    # The CPU fixture does not establish these models as ready on local targets.
    # cause fdf67eb45; ruling: machines 11:35 Sat
    # Managed selection is deferred; the same byte/inventory refusals now
    # come from the host's canonical preparation rather than SDK readiness.
    (("audio", "tts"), "local-managed"): ("CapabilityRuntimeError", "managed model bytes differ from the declared digest: config.json", "Plan 34"),
    (("audio", "sfx"), "local-managed"): ("CapabilityRuntimeError", "managed model bytes differ from the declared digest: config.json", "Plan 34"),
    (("video", "i2v"), "local-managed"): ("CapabilityRuntimeError", "MiniMaxH3AudioVAECompatibility", "Plan 34: local inventory"),
    (("audio", "tts"), "attached"): ("GenerationReadinessError", "workflow-local model is not present locally: config.json", "Plan 34: local inventory"),
    (("audio", "sfx"), "attached"): ("GenerationReadinessError", "target is missing checkpoint 'hunyuanvideo_foley_xl.pth'", "Plan 34: local inventory"),
    # h3 declares the kind's plain inputs (5fe9ed7a0): a prompt plus an image now resolves to h3 on local and attached targets
    # (recorded no-LTX-fallback limit), whose workflow needs BasicGuider; the CPU fixture's object_info does not offer it.
    (("video", "i2v"), "attached"): ("GenerationReadinessError", "BasicGuider", "Plan 34: local inventory"),
}


def _video_source(path, size, duration=1):
    import subprocess
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"color=c=blue:s={size}:r=24:d={duration}", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
                   check=True, timeout=60)
    return path


def _capability_call(capability):
    modality, mode = capability
    def call(facade, controls, tmp):
        inputs = dict(PROMPTS[capability])
        if capability == ("image", "edit"):
            from PIL import Image
            source = tmp / "source.png"
            Image.new("RGB", (64, 64), (200, 30, 30)).save(source)
            inputs["image"] = str(source)
        if capability == ("video", "i2v"):
            from PIL import Image
            source = tmp / "start.png"
            Image.new("RGB", (64, 64), (30, 30, 200)).save(source)
            inputs["image_ref"] = str(source)
        if capability == ("audio", "sfx"):
            inputs["video_ref"] = str(_video_source(tmp / "source.mp4", "256x144"))
        if modality == "image":
            return facade.image(mode=mode, **controls, **inputs)
        if modality == "audio":
            return facade.audio(mode=mode, **controls, **inputs)
        return facade.video(**controls, **inputs)
    return call


@pytest.mark.parametrize(
    "capability,target_kind,align_mode",
    [pytest.param(c, t, "check", id=f"{'/'.join(c)}-{t}",
                  # CPU cannot verify the 1.9GB pinned turbo LoRA hash h3's validate step re-hashes (Plan 34; as the TTS local cell).
                  marks=[pytest.mark.gpu] if (c, t) == (("video", "h3"), "local-managed") else [])
     for t in TARGET_KINDS for c in CAPABILITIES]
    + [pytest.param(("audio", mode), target, "trust", id=f"audio/{mode}-{target}-trust")
       for mode in ("tts", "sfx") for target in ("local-managed", "attached")])
# Slow on purpose: the video/h3 cells measured 267-304 s on hosted Lanes; the suite default is 120 s.
@pytest.mark.timeout(600)
def test_capability_reaches_generation_on_each_target(capability, target_kind, align_mode, tmp_path, monkeypatch,
                                                      real_runtime, tuple_sources, request):
    composed = set()
    managed_install = worker_install = None
    if capability[0] == "video" and target_kind != "attached":
        # H3 admits its capabilities against the install's product source pins, so each video cell holds the
        # CPU install that retains them all. On the machine the job runs for real: the controller and the
        # worker each hold one, and the controller builds the canonical graph
        # (as test_h3_av_through_the_runpod_machine).
        controller_install = request.getfixturevalue("pinned_h3_managed_install")
        if target_kind == "runpod":
            worker_install = request.getfixturevalue("pinned_worker_h3_managed_install")
            monkeypatch.setattr(_engine_recipe, "load_recipe", _PRODUCT_LOAD_RECIPE)
        else:
            managed_install = controller_install
    if capability == ("video", "h3"):
        # The job directory (and the candidate composed in it) is removed when the run ends; hash it first.
        import hashlib, shutil
        real_rmtree = shutil.rmtree
        def hashing_rmtree(path, *args, **kwargs):
            if Path(path).name.startswith("astrid-job-"):
                composed.update(hashlib.sha256(f.read_bytes()).hexdigest()
                                for f in Path(path).rglob("*.composed.*") if "compose" in f.parts)
            return real_rmtree(path, *args, **kwargs)
        monkeypatch.setattr(shutil, "rmtree", hashing_rmtree)
    if capability == ("video", "h3"):
        import subprocess
        source = tmp_path / "source.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "color=c=blue:s=1024x576:r=24", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                        "-frames:v", "57", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
                        str(source)], check=True, timeout=120)
        h3_request, request_path = _h3_request(tmp_path)
        assets = tmp_path / "assets.json"
        assets.write_text(json.dumps({h3_request["media"][0]["asset"]["id"]: str(source), "source": str(source)}))
        h3_classes = set(json.loads((Path(__file__).resolve().parents[1]
                                     / "fixtures/h3_cpu/object_info_h3_runpod_graph_closure.json").read_text()))
        registry_cache = tmp_path / "vibecomfy-registry-cache"
        monkeypatch.setenv("VIBECOMFY_REGISTRY_CACHE", str(registry_cache))
        h3_classes |= _h3_built_classes(request_path, json.loads(assets.read_text()), tmp_path, registry_cache)
        def call(facade, controls, tmp):
            # The request's handle must name the actual bytes in this project.
            digest = controls["client"].media.import_file(project=controls["project"], path=source).data["object_id"]
            _, run_path = _h3_request(tmp, asset_id=digest)
            run_assets = tmp / "run-assets.json"
            run_assets.write_text(json.dumps({digest: str(source), "source": str(source)}))
            return facade.video(entry="h3", request=str(run_path), asset_map=str(run_assets), **controls)
        drive = dict(extra_classes=h3_classes, call=call, machine_identity=True, h3_output=True,
                     execute_uploaded_job=target_kind == "runpod", pinned_install=worker_install)
    elif capability == ("video", "i2v") and target_kind == "runpod":
        # The kind's default resolves to h3, whose machine run returns its build commitment under the
        # credential-verified machine identity and a graph of its own classes.
        h3_classes = set(json.loads((Path(__file__).resolve().parents[1]
                                     / "fixtures/h3_cpu/object_info_h3_runpod_graph_closure.json").read_text()))
        drive = dict(call=_capability_call(capability), extra_classes=h3_classes, machine_identity=True, h3_output=True,
                     execute_uploaded_job=True, pinned_install=worker_install)
    else:
        drive = dict(call=_capability_call(capability))
    drive["managed_install"] = managed_install
    if align_mode == "trust":
        drive["trusted_inventory"] = True
        call = drive["call"]
        drive["call"] = lambda facade, controls, tmp: call(facade, {**controls, "align": "trust"}, tmp)
    red = _RED.get((capability, target_kind)) if align_mode == "check" else None
    if red and red[0] != "result":
        # Checked inventory refusal, with its remaining owner recorded in _RED
        with pytest.raises(Exception) as caught:
            with _drive(capability, tmp_path, monkeypatch, real_runtime, tuple_sources, target_kind=target_kind, **drive):
                pass
        assert type(caught.value).__name__ == red[0] and red[1] in str(caught.value), repr(caught.value)[:2000]
        return
    with _drive(capability, tmp_path, monkeypatch, real_runtime, tuple_sources, target_kind=target_kind,
                **drive) as (client, project_id, provider, result):
        if red:
            # Checked inventory refusal, with its remaining owner recorded in _RED
            assert not result.ok and red[1] in json.dumps(result.to_dict(), default=str)
            return
        assert result.ok, json.dumps(result.to_dict(), default=str)[:4000]
        if align_mode == "trust":
            opened = client.media.open(project_id, result.manifest_ref, materialize=True,
                                       cache_root=tmp_path / "trusted-receipt", preview_bytes=0)
            assert opened.ok, opened.error
            receipt = json.loads(Path(opened.data['local_path']).read_bytes())
            assert receipt['evidence']['producer']['alignment'] == {
                'mode': 'trust', 'status': 'unverified', 'verified': False}
        delivered = deliver_generation(result, client=client, out=tmp_path / "delivered", project=project_id)
        assert delivered, "nothing was delivered"
        if capability == ("video", "h3") and target_kind != "runpod":
            # The composed candidate (vibecomfy.run's after_outputs) is what is delivered, not the raw generation.
            import hashlib
            files = [f for f in (tmp_path / "delivered").rglob("*") if f.is_file() and f.suffix == ".mkv"]
            assert len(files) == 1, files
            delivered_sha = hashlib.sha256(files[0].read_bytes()).hexdigest()
            raw = {hashlib.sha256(data).hexdigest() for data, _mime in provider.comfy.outputs.values()}
            assert composed, "no composed candidate was observed in the job directory"
            assert delivered_sha in composed, (delivered_sha, composed)
            assert delivered_sha not in raw, "the raw generated output was delivered"
        if target_kind == "runpod":
            _assert_ran_on_the_machine(provider)
        else:
            assert provider.comfy.prompts and not provider.comfy.rejections
            assert provider.comfy.views, "no output was retrieved over /view"
        assert client.tasks.show(result.task_id).data["state"] == "succeeded"


# Slow on purpose: measured about 186 s on hosted Lanes; the suite default is 120 s.
@pytest.mark.timeout(300)
def test_h3_facade_passes_its_after_outputs_job_and_the_hook_composes_the_candidate(tmp_path, monkeypatch, real_runtime, tuple_sources):
    """Facade level: generate --entry h3 builds, hands vibecomfy.run its after_outputs job, and that job's hook
    turns the generated video into the composed and verified candidate (not the raw output)."""
    import hashlib
    import importlib
    request, request_path = _h3_request(tmp_path)
    source = _video_source_av(tmp_path / "source.mp4")
    assets = {request["media"][0]["asset"]["id"]: str(source), "source": str(source)}
    assets_path = tmp_path / "assets.json"
    assets_path.write_text(json.dumps(assets))
    h3_classes = set(json.loads((Path(__file__).resolve().parents[1]
                                 / "fixtures/h3_cpu/object_info_h3_runpod_graph_closure.json").read_text()))
    registry_cache = tmp_path / "vibecomfy-registry-cache"
    monkeypatch.setenv("VIBECOMFY_REGISTRY_CACHE", str(registry_cache))
    h3_classes |= _h3_built_classes(request_path, assets, tmp_path, registry_cache)
    captured = {}

    class Stop(Exception):
        pass

    def workflow(self, **kwargs):
        # Where vibecomfy.run would run: the job directory build wrote still exists during the call.
        captured.update(kwargs)
        spec = json.loads(kwargs["after_outputs_job"])
        assert Path(spec["job_dir"], "h3", "build-state.json").is_file()
        # The facade's staged copy of the source is removed with the call; read it while it exists.
        captured["staged_bytes"] = Path(spec["files"]["asset_map"][captured["digest"]]).read_bytes()
        # The host hands the hook the build it admitted; the stand-in admits the one this job directory holds.
        from astrid.core.execution.build_commitment import retain_context
        stages = importlib.import_module("_h3_av_pack.shared.stages")
        proposal = stages.build_commitment_proposal(stages.load_build_state(Path(spec["job_dir"]) / "h3"))
        spec["execution_context"] = retain_context({"build_commitment": proposal}, task_id="task-1",
                                                   attempt_id="attempt-1").for_role("vibecomfy_run:0")
        run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
        generated = _video_source_av(tmp_path / "generated.mp4", seconds=4.5, size="1024x576")
        captured["generated"] = generated
        captured["composed"] = Path(run._after_outputs(spec)([generated])[0])
        captured["composed_bytes"] = captured["composed"].read_bytes()
        raise Stop

    monkeypatch.setattr(GenerationFacade, "workflow", workflow)

    def call(facade, controls, tmp):
        # The request's handle must name the actual bytes in this project.
        digest = captured["digest"] = controls["client"].media.import_file(
            project=controls["project"], path=source).data["object_id"]
        _, run_path = _h3_request(tmp, asset_id=digest)
        run_assets = tmp / "run-assets.json"
        run_assets.write_text(json.dumps({digest: str(source), "source": str(source)}))
        try:
            facade.video(entry="h3", request=str(run_path), asset_map=str(run_assets), **controls)
        except Stop:
            return None
    with _drive(("video", "h3"), tmp_path, monkeypatch, real_runtime, tuple_sources, extra_classes=h3_classes,
                call=call, machine_identity=True, target_kind="attached", h3_output=True):
        pass
    spec = json.loads(captured["after_outputs_job"])
    # The facade resolves the request's handle to the project's own copy of the source.
    asset_map = spec["files"]["asset_map"]
    assert spec["entry"] == "h3" and set(asset_map) == {captured["digest"], "source"}
    assert asset_map["source"] == str(source)
    assert captured["staged_bytes"] == source.read_bytes()
    generated = captured["generated"]
    assert hashlib.sha256(captured["composed_bytes"]).hexdigest() != hashlib.sha256(generated.read_bytes()).hexdigest()
    assert captured["composed_bytes"]


def _video_source_av(path, seconds=2.4, size="1024x576"):
    import subprocess
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"color=c=blue:s={size}:r=24:d={seconds}",
               "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    if seconds == 2.4:
        command += ["-frames:v", "57"]
    subprocess.run([*command, "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path)],
                   check=True, timeout=120)
    return path


def test_attached_comfy_outlives_host_shutdown_of_an_unreleased_attempt(tmp_path, monkeypatch, real_runtime,
                                                                        tuple_sources):
    """The attached stand-in serves until the host has released its last attempt.

    The host publishes a task's result before its finally cancels the attempt's
    witnessed prompts and releases the managed session. A caller that observed
    the result can reach host shutdown while that release is still pending;
    shutdown then fences the still-current adapter and repeats the scoped
    cancellation against the attached ComfyUI. A stand-in stopped ahead of the
    host refuses that cancellation and leaves custody unresolved.
    """
    from astrid.core.execution.managed_tool_session import ManagedToolSession
    shutting_down = threading.Event()
    begin_shutdown, release = GenericPackHost._begin_shutdown, ManagedToolSession.release

    def observed_shutdown(self):
        shutting_down.set()
        return begin_shutdown(self)

    def held_release(self, **kwargs):
        assert shutting_down.wait(60), "the host never began shutting down"
        return release(self, **kwargs)

    monkeypatch.setattr(GenericPackHost, "_begin_shutdown", observed_shutdown)
    monkeypatch.setattr(ManagedToolSession, "release", held_release)
    with _drive(("audio", "music"), tmp_path, monkeypatch, real_runtime, tuple_sources, target_kind="attached",
                call=_capability_call(("audio", "music"))) as (client, project_id, provider, result):
        assert result.ok, json.dumps(result.to_dict(), default=str)[:4000]
        assert client.tasks.show(result.task_id).data["state"] == "succeeded"
    assert provider.comfy.prompts and not provider.comfy.rejections

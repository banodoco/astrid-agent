"""CPU RunPod-as-a-machine journeys: real Runtime, host, lease owner and HTTPS transport.

Plan 32 T5. Only provider HTTP is doubled: RunPod GraphQL/REST and the pod agent.
These provider journeys answer the pod-side generation command with a fake:
it writes the job's output tree,
``result.json``, a real ``wrapper-manifest.json`` with its sha256 line, and
``progress.json`` once per poll. No ``/engines/`` request is ever made.

Journeys: a cold run then a warm second run; a custody change that refuses
reuse; cancel mid-poll; a bad mount mapping that fails before install.
"""
from __future__ import annotations

import ast
import base64
import hashlib
import io
import json
import re
import shlex
import socket
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import requests
from PIL import Image

from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
from astrid.core.generation import engine_recipe, engine_runner
from astrid.core.generation.delivery import deliver_generation
from astrid.packs.runpod import remote_placement, target_selection
from astrid.packs.runpod.cuda_versions import DEFAULT_ALLOWED_CUDA_VERSIONS
from astrid.sdk import AstridClient
from astrid.sdk.generation import GenerationFacade
from astrid.sdk.remote import RemoteAstridClient
from astrid.sdk.workspace_client import WorkspaceClient
from tests.integrations.test_runpod_host_endpoint_r5 import tuple_sources  # noqa: F401  (fixture)

pytestmark = pytest.mark.integration

POD = "cpupod"
VOLUME = {"id": "volcpu1", "name": "cpu-models", "size_gb": 100, "mount_path": "/workspace"}
DC = "DC-unpinned"
#: Pod polls before the fake generation job exits (each poll writes one phase).
PHASES = ({"phase": "align"}, {"phase": "submit"}, {"phase": "executing", "current": 1, "total": 1},
          {"phase": "fetch"})


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def tuple_pins(source_root):
    """The (repository, commit) pins of the shared source tuple; no installed release manifest."""
    return {directory: ("https://example.invalid/" + Path(directory).name, subprocess.check_output(
        ["git", "-C", str(Path(source_root) / directory), "rev-parse", "HEAD"], text=True).strip())
        for directory in remote_placement.SOURCE_DIRS}


#: The exact ``task`` field in generated job metadata. Its value is an opaque
#: 32-character lowercase hex, so the forbidden port digits may occur inside
#: it by chance; only that exact field value is excluded from the port check.
_TASK_ID_FIELD_RE = re.compile(r'("task"\s*:\s*")[0-9a-f]{32}(")')


def _assert_no_forbidden_port(detached):
    """Refuse a ``--port`` flag or the pod door port in a generation command.

    The digits inside a valid ``task`` field value above are the only
    excluded occurrence; the same digits anywhere else still fail.
    """
    assert "--port" not in detached
    assert "17340" not in _TASK_ID_FIELD_RE.sub(r"\1\2", detached)


class MachineProviderHTTP:
    """RunPod GraphQL/REST and pod-agent contracts for the machine route."""

    def __init__(self, claim_path, attempts, *, volume=None):
        self.claim_path, self.attempts, self.volume = claim_path, attempts, volume
        self.events, self.commands, self.pods, self.files = [], [], [], {}
        self.agent_jobs, self.detached = {}, {}
        self.deploys = 0
        self.pod_id = POD  # the current (latest) pod; each deploy gets a new id
        self.killed = []
        self.mount_id, self.mount_path = 7, (volume or {}).get("mount_path")
        self.expect_entry = "cpu-image"  # None: any entry, or a shipped workflow
        self.generations = []  # job.json of every generation job the pod ran
        self.selections = []  # selection.json of every shipped selection the pod read
        self.seen_controller_progress = []
        # The pod's one Runtime (T5f): container-disk state of the current pod.
        self.fail_reset = False
        self.job_failure = None  # (exit code, stdout bytes): the generation job fails instead of finishing
        self.corrupt_manifest = False  # the job prints a manifest digest the uploaded manifest does not match
        # Most provider journeys intentionally stub the pod-side executable. A
        # focused public-route test can opt in to running the uploaded job at the
        # real local_job seam while keeping this provider's HTTP and cleanup model.
        self.execute_uploaded_job = None
        self.no_stock = False  # the data-centre stock query reports nothing available
        self.resets = []  # each detached pod_reset: when, what it removed, the lease then
        self._new_pod_state()
        self.job_hold = threading.Event()
        self.job_hold.set()
        image = io.BytesIO()
        Image.new("RGB", (16, 16), (12, 34, 56)).save(image, format="PNG")
        self.image = image.getvalue()
        self.receipts = {}
        self.receipt = self._receipt_for("comfyui")

    # -- evidence ------------------------------------------------------------

    def _receipt_for(self, engine):
        """The pod's install receipt for a RunPod engine, from that engine's own recipe and lock."""
        if engine not in self.receipts:
            self.receipts[engine] = self._install_receipt(engine)
        return self.receipts[engine]

    def _install_receipt(self, engine, root=None):
        from dataclasses import asdict
        from astrid.core.generation.engine_contracts import (
            DownloadResult, HealthEvidence, InstallReceipt, StepReceipt,
        )
        recipe = engine_recipe.load_recipe(engine, "linux-x86_64-cu130")
        root = root or f"/root/astrid/engines/{engine}"
        models_root = f"/workspace/astrid/engines/{engine}/models" if self.volume is not None else None
        plan = engine_runner.plan_install(recipe, root=root, placement="local", models_root=models_root)
        lock = engine_recipe.load_model_lock(recipe.models_lock)
        stamp = datetime.now(timezone.utc).isoformat()
        receipt = InstallReceipt(
            "astrid.engine-install.v1", f"cpu-http-install-{engine}", plan.engine, plan.platform, plan.placement,
            root, "installed", False, plan.recipe_sha256, plan.models_lock_sha256,
            {env.name: (env.requirements.packaged_lock.sha256 if env.requirements.packaged_lock
                        else _sha(env.name.encode())) for env in recipe.environments},
            {source.name: source.pin.revision for source in recipe.sources},
            tuple(DownloadResult(model.name, (models_root or root + "/models") + "/" + model.destination, "downloaded",
                                 model.bytes, model.sha256, True, 0) for model in lock.models),
            tuple(StepReceipt(step.id, step.kind, "executed", "passed", {}) for step in plan.steps),
            HealthEvidence("healthy", stamp, _sha(b"{}"), True), stamp, stamp, None,
            models_root=models_root,
        )
        engine_runner._parse_receipt(asdict(receipt), plan)
        return asdict(receipt)

    def _new_pod_state(self):
        self.pod_state, self.active_job, self.template = "absent", None, False
        self.watchdog_publications = []
        # Plan 133 M6: each preparation arms the pod's own removal, at its watchdog's deadline.
        self.self_termination = []  # the seconds each arming sleeps before runpodctl removes the pod

    def kinds(self, *names):
        return [c for c in self.commands if any(name in c for name in names)]

    # -- provider ------------------------------------------------------------

    def graphql(self, body):
        query = body["query"]
        variables = body.get("variables", {})
        self.events.append(("graphql", query.split("{")[0].strip(), variables))
        if "GpuCatalogue" in query:
            return {"gpuTypes": [{"id": "gpu-exact", "displayName": "CPU fixture GPU"}]}
        if "DataCenterStock" in query:
            assert variables["availability"]["allowedCudaVersions"] == list(DEFAULT_ALLOWED_CUDA_VERSIONS)
            return {"dataCenters": [{"id": DC, "storageSupport": self.volume is not None,
                    "gpuAvailability": [{"gpuTypeId": "gpu-exact", "available": not self.no_stock,
                                         "stockStatus": "None" if self.no_stock else "High"}]}]}
        if "DataCenterPrices" in query:
            return {"gpuTypes": [{"id": "gpu-exact", "dc0": {"stockStatus": "High", "uninterruptablePrice": 1.0}}]}
        if "gpuTypes(input:" in query:
            requested = re.search(r'id: "([^"]+)"', query)[1]
            assert requested in {"gpu-exact", "CPU fixture GPU"}
            return {"gpuTypes": [{"id": requested, "displayName": "CPU fixture GPU"}]}
        if "query GpuTypes" in query:
            assert 'id: "gpu-exact"' in query
            return {"gpuTypes": [{"id": "gpu-exact", "displayName": "CPU fixture GPU"}]}
        if "podFindAndDeployOnDemand" in query:
            record = json.loads(self.claim_path.read_text())
            assert record["state"] == "allocation_pending" and record["lease"]["state"] == "preparing"
            assert json.loads(re.search(r"allowedCudaVersions: (\[[^\]]+\])", query)[1]) == list(
                DEFAULT_ALLOWED_CUDA_VERSIONS)
            if self.volume is None:
                assert "networkVolumeId" not in query
            else:
                assert f'networkVolumeId: "{self.volume["id"]}"' in query
            assert 'gpuTypeId: "gpu-exact"' in query and record["request_name"] in query
            assert not self.pods, "a second pod was deployed while one exists"
            self.deploys += 1
            self.pod_id = POD if self.deploys == 1 else f"{POD}{self.deploys}"
            self._new_pod_state()
            self.pods.append({"id": self.pod_id, "name": record["request_name"],
                "desiredStatus": "RUNNING", "actualStatus": "RUNNING", "costPerHr": 1.0, "gpuCount": 1,
                "imageName": record["worker_image"],
                "networkVolumeId": self.volume["id"] if self.volume else None,
                **({"volumeMountPath": self.volume["mount_path"]} if self.volume else {}),
                "dataCenterId": DC, "machineType": "CPU fixture GPU",
                "machine": {"gpuTypeId": "gpu-exact", "gpuDisplayName": "CPU fixture GPU", "dataCenterId": DC}})
            return {"podFindAndDeployOnDemand": self.pods[0]}
        if "podMounts" in query:
            # Typed mounts, as runpod_lifecycle.discovery.observe_pod_mounts reads them (f2948817).
            assert f'podId: "{self.pod_id}"' in query
            mounts = [] if self.volume is None else [{"volumeId": self.volume["id"], "volumeType": "NETWORK_VOLUME",
                                                      "mountPath": self.mount_path, "readOnly": False}]
            return {"pod": {"id": self.pod_id, "volumeMounts": mounts}}
        if "networkVolumes" in query:
            return {"myself": {"networkVolumes": self._volumes()}}
        if "myself" in query:
            return {"myself": {"pods": self.pods}}
        if "pod(" in query:
            return {"pod": self.pods[0] if self.pods else None}
        raise AssertionError("unexpected provider GraphQL operation")

    def _volumes(self):
        assert self.volume is not None, "ephemeral route queried volumes"
        return [{"id": self.volume["id"], "name": self.volume["name"], "size": self.volume["size_gb"],
                 "dataCenterId": DC}]

    # -- pod agent commands --------------------------------------------------

    def command(self, command):
        self.commands.append(command)
        if command.startswith("python3 -c ") and "__pod_watchdog__" in command:
            # Claim publishes the watchdog before preparation. Its bounded
            # transport runs in a spawned process and reaches this same peer.
            loader = ast.parse(shlex.split(command)[2])
            call = loader.body[-1].value
            assert isinstance(call, ast.Call) and ast.unparse(call.func) == "scope['main']"
            operation, deadline, generation = ast.literal_eval(call.args[0])
            record = json.loads(self.claim_path.read_text())
            assert operation == "publish"
            assert deadline == record["self_stop"]["deadline"]
            assert generation == record["self_stop"]["generation"]
            if self.watchdog_publications:
                previous_deadline, previous_generation = self.watchdog_publications[-1]
                assert (generation > previous_generation
                        or (generation == previous_generation and deadline == previous_deadline))
            self.watchdog_publications.append((deadline, generation))
            return 0, ""
        if command.startswith("command -v runpodctl "):
            # Self-termination arming: the pod removes itself once its watchdog's deadline passes, without a host.
            # This image has runpodctl, so the backgrounded timer is armed and the command exits 0 at once.
            armed = re.fullmatch(
                r"command -v runpodctl >/dev/null \|\| exit 97; setsid nohup sh -c "
                r"'sleep (\d+); exec runpodctl remove pod \"\$RUNPOD_POD_ID\"' </dev/null >/dev/null 2>&1 &",
                command)
            assert armed, command
            seconds = int(armed[1])
            record = json.loads(self.claim_path.read_text())
            # Armed for the deadline its watchdog was published with just before: the claim rounded up the
            # lifetime left when it read its clock, which precedes this command by that publication (a spawned
            # process: seconds at most, even on a loaded machine). The pod never outlives the deadline.
            remaining = record["self_stop"]["deadline"] - time.time()
            assert seconds - 6 < remaining <= seconds, (seconds, remaining)
            self.self_termination.append(seconds)
            return 0, ""
        if command == "true":
            return 0, ""  # the claim's authenticated readiness probe
        if command.startswith("grep '^pod_watchdog: identity=' "):
            from astrid.packs.runpod.pod_watchdog import IDENTITY_LOG_PATH, IDENTITY_MARK

            assert shlex.split(command) == ["grep", "^" + IDENTITY_MARK, str(IDENTITY_LOG_PATH),
                                            "|", "tail", "-n", "1"]
            lines = self.files.get(str(IDENTITY_LOG_PATH), b"").decode().splitlines()
            reports = [line for line in lines if line.startswith(IDENTITY_MARK)]
            return 0, reports[-1] + "\n" if reports else ""
        if command.startswith("grep -a '^LOGS_MANIFEST_SHA256=' "):
            argv = shlex.split(command)
            assert len(argv) == 8 and argv[:3] == ["grep", "-a", "^LOGS_MANIFEST_SHA256="]
            assert argv[4:] == ["|", "tail", "-n", "1"]
            reports = [line for line in self.files.get(argv[3], b"").split(b"\n")
                       if line.startswith(b"LOGS_MANIFEST_SHA256=")]
            return 0, (reports[-1] + b"\n").decode(errors="replace") if reports else ""
        if command.startswith("/opt/astrid/bin/python -c "):
            argv = shlex.split(command)
            reader = ("import base64,os,stat,sys;"
                      "fd=os.open(sys.argv[1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK);"
                      "s=os.fstat(fd);"
                      "(stat.S_ISREG(s.st_mode) and s.st_size<=1048576) or sys.exit(2);"
                      "data=os.read(fd,1048577);"
                      "len(data)<=1048576 or sys.exit(2);"
                      "print(base64.b64encode(data).decode())")
            assert len(argv) == 4 and argv[2] == reader
            assert argv[3].endswith("/.astrid-engine/install.json")
            # Uploaded fake files are regular byte files. Never reconstruct a
            # receipt here: the real product parses and compares these bytes.
            data = self.files.get(argv[3])
            if data is None:
                return 1, ""
            if not isinstance(data, bytes) or len(data) > 1048576:
                return 2, ""
            return 0, base64.b64encode(data).decode() + "\n"
        if command.startswith("test -f "):
            return (0 if shlex.split(command)[2] in self.files else 1), ""
        if "base64 -d" in command and '"$d/command.sh"' in command:
            directory = shlex.split(command.splitlines()[1])[0].removeprefix("d=")
            detached = base64.b64decode(re.search(r"printf %s (\S+) \| base64 -d", command)[1]).decode()
            self.commands.append(detached)
            self.files.update({directory + "/pid": b"123", directory + "/stderr": b""})
            if "pod_reset reset" in detached:
                self._reset(directory, detached)
            elif "pod_bootstrap.sh" in detached:
                self.files[self._marker(detached)] = b"ok"
                self._exit(directory, 0, b"")
            elif re.search(r"engines install (\S+) --platform linux-x86_64-cu130", detached):
                engine = re.search(r"engines install (\S+) --platform", detached)[1]
                if self.volume is not None:
                    # Cause: 7e3314ad2 (b67aa4424 removed the old flag); ruling: machines 05:32 Sat.
                    install_argv = shlex.split(detached)
                    assert install_argv[install_argv.index("--models-root") + 1] == f"/workspace/astrid/engines/{engine}/models"
                    assert "--model-cache-root" not in detached
                self.files[f"/root/astrid/engines/{engine}/.astrid-engine/install.json"] = json.dumps(
                    self._receipt_for(engine)).encode()
                self._exit(directory, 0, b"")
            else:
                self._start_generation(directory, detached)
            return 0, ""
        if ': > "$d/cancel"' in command:
            # detached_cancel: signal the recorded group; a finished job keeps its exit.
            directory = shlex.split(command.splitlines()[0])[0].removeprefix("d=")
            job = self.detached[directory]
            if directory + "/exit" not in self.files:
                job["state"] = "cancelled"
                self.files[directory + "/status"] = b"cancelled"
            self.events.append(("detached_cancel", directory))
            return 0, ""
        if "pod-state:" in command:
            return 0, "pod-state:" + ("pending" if self.active_job is not None else self.pod_state) + "\n"
        if command.startswith("rm -rf "):
            gone = shlex.split(command)[2]
            for path in [p for p in self.files if p.startswith(gone + "/")]:
                del self.files[path]
            return 0, ""
        if "engines status" in command:
            engine = re.search(r"engines status (\S+)", command)[1]
            installed = f"/root/astrid/engines/{engine}/.astrid-engine/install.json" in self.files
            return 0, json.dumps(self._receipt_for(engine) if installed else None)
        if command.startswith("python3 -c ") and "ASTRID_STORAGE_DIAGNOSTIC" in command:
            return self._storage_probe(command)
        if command.startswith(("cat ", "tail ")):
            argv = shlex.split(command)
            data = self.files.get(argv[-1], b"")
            if argv[:2] == ["tail", "-c"]:
                count = int(argv[2])
                assert len(argv) == 4 and count >= 0
                data = data[-count:] if count else b""
            return 0, data.decode(errors="replace")
        if command.startswith("sha256sum "):
            path = shlex.split(command)[1]
            return 0, _sha(self.files[path]) + "  " + path
        assert command.startswith("mkdir -p "), command
        return 0, ""

    def _marker(self, detached):
        work = re.search(r"cd (\S+);", detached)[1].strip("'")
        digest = work.rsplit("upload-", 1)[1]
        return f"{remote_placement.BOOTSTRAP_ROOT}/{digest}/ok"

    def _exit(self, directory, code, stdout):
        self.files.update({directory + "/status": b"exited", directory + "/exit": str(code).encode(),
                           directory + "/stdout": stdout})

    def _storage_probe(self, command):
        request = json.loads(base64.b64decode(shlex.split(command)[-1]))
        mapping = request.pop("provider_mapping")
        assert mapping["schema"] == "runpod.provider-mounts.v1" and mapping["pod_id"] == self.pod_id
        if not [e for e in self.events if e[0] == "storage_probe"]:
            # The first probe of a pod precedes every install write (a warm reuse re-probes later).
            assert not any(path.endswith("/.astrid-engine/install.json") for path in self.files), "probe after install"
        self.events.append(("storage_probe", request["mount"]))
        return 0, json.dumps({**request, "cache_device": 64768, "cache_mount_id": self.mount_id,
                              "free_bytes": 10**12, "total_bytes": 2 * 10**12, "local_free_bytes": 10**12})

    def _reset(self, directory, detached):
        """``pod_reset reset``: template on a fresh pod, else restore + replace; sweep; ready.json."""
        argv = shlex.split(next(line for line in detached.splitlines() if "pod_reset reset" in line))
        dirs = [argv[argv.index(flag) + 1] for flag in ("--run-dir", "--job-dir") if flag in argv]
        record = json.loads(self.claim_path.read_text())
        self.resets.append({"at": len(self.events), "dirs": dirs, "active": self.active_job,
                            "lease": record["lease"]["state"], "job": dict(record["lease"].get("job") or {})})
        self.events.append(("reset", dirs[0] if dirs else None))
        if self.fail_reset and dirs:
            self.pod_state = "absent"
            self._exit(directory, 1, json.dumps({"reset": "failed", "error": "ResetError: replace refused"}).encode())
            return
        for gone in dirs:
            for path in [p for p in self.files if p.startswith(gone + "/")]:
                del self.files[path]
        taken = not self.template
        self.template, self.pod_state, self.active_job = True, "ready", None
        self._exit(directory, 0, json.dumps({"reset": "ok", "removed": len(dirs),
                                             "template": "taken" if taken else "restored"}).encode())

    def _start_generation(self, directory, detached):
        # Provider-only journeys answer the pod command here; the shipped-job seam
        # is exercised through real run_job in test_remote_machine_job_seam_cpu.py.
        # T5f: the job's one command opens the prepared connection under the reset lock.
        assert "ensure_runtime" not in detached and "astrid-runtime" not in detached, "a job ran up/connect"
        assert "export ASTRID_PREPARED_CONNECTION=/root/astrid/prepared-connection.json" in detached
        assert "flock -s 9" in detached and "ASTRID_RUNTIME_DOOR_PORT=0" in detached
        assert self.pod_state == "ready" and self.active_job is None, "a job started on a pod with no ready reset"
        active = next(row for row in detached.splitlines()
                      if row.startswith("/opt/astrid/bin/python -c ") and "active-job.json" in row)
        self.active_job = {**json.loads(shlex.split(active)[3]), "job_dir": directory}
        assert detached.index("generate list --json") < detached.index("--placement local")
        argv = shlex.split(next(line for line in detached.splitlines() if "--placement local" in line).split(" > ")[0])
        assert argv[1] == "generate" and argv[3:5] == ["--placement", "local"], argv
        assert self.expect_entry is None or argv[2] == self.expect_entry, argv
        _assert_no_forbidden_port(detached)
        root = argv[argv.index("--job") + 1].rsplit("/", 1)[0]
        job = json.loads(self.files[root + "/job.json"])
        assert f"export ASTRID_PACKS_PATH={root}/selection/packs" in detached
        # The command's own listing reads the shipped selection (every job, a workflow job too).
        shipped = self._shipped(root)
        if argv[2] != "workflow":
            # The entry resolves from the pod's built-ins or the shipped selection only.
            assert argv[2] in [*self.listed, *shipped], (argv[2], self.listed)
        assert argv[2] == (job["entry"] or "workflow")
        execution = job["execution"]
        assert set(execution) >= {"python", "companion", "source"}
        for name in ("python", "companion", "source", "managed_assets", "source_video"):
            if name in execution:
                # Input files ship inside the job directory, digest-checked after upload.
                assert execution[name].startswith(root + "/in/") and execution[name] in self.files
        self.generations.append(job)
        self.detached[directory] = {"state": "running", "root": root, "polls": 0, "job": job}
        self.files[directory + "/status"] = b"running"

    def _advance(self, directory):
        """One detached poll of the generation job: write its next phase, exit after the last."""
        job = self.detached[directory]
        if job["state"] != "running":
            return
        if not self.job_hold.is_set():
            return  # held running (cancel journey)
        root, index = job["root"], job["polls"]
        job["polls"] += 1
        self.files[root + "/progress.json"] = json.dumps(PHASES[min(index, len(PHASES) - 1)]).encode()
        if index == 2:
            # A phase written at an earlier poll is already in the controller's attempt file.
            for path in Path(self.attempts).rglob(".astrid-progress.json"):
                self.seen_controller_progress.append(json.loads(path.read_text()))
        if index < len(PHASES) - 1:
            return
        if self.job_failure is not None:
            job["state"] = "exited"
            self._exit(directory, self.job_failure[0], self.job_failure[1])
            return
        out = root + "/out"
        if self.execute_uploaded_job is not None:
            future = job.get("execution_future")
            if future is None:
                from concurrent.futures import ThreadPoolExecutor

                executor = getattr(self, "execution_executor", None)
                if executor is None:
                    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cpu-uploaded-job")
                    self.execution_executor = executor
                future = executor.submit(self.execute_uploaded_job, root, job["job"])
                job["execution_future"] = future
                return
            if not future.done():
                return
            result, actual_tree = future.result()
            if result.get("status") == "running":
                # The real local_job can take longer than one HTTP poll. Keep
                # the detached task live and let the next exit poll collect it.
                return
            tree = {f"{out}/{relative}": data for relative, data in actual_tree.items()}
        else:
            # The producer's own result manifest, written by the same helpers vibecomfy.run uses.
            import tempfile
            from astrid.pack_api import build_manifest, write_manifest
            name, data, media_type = self.output_for(job["job"])
            with tempfile.TemporaryDirectory() as scratch:
                (Path(scratch) / "artifacts").mkdir()
                (Path(scratch) / "artifacts" / name).write_bytes(data)
                write_manifest(Path(scratch) / "manifest.json", build_manifest(
                    kind="vibecomfy.run", inputs={}, created=datetime.now(timezone.utc).isoformat(),
                    outputs=[{"path": f"artifacts/{name}", "name": "vibecomfy_run", "ordinal": 0, "role": "result",
                              "is_primary": True, "media_type": media_type}],
                    schema_version=2, warnings=[], engine_run_id=None, engine_prompt_id=None))
                manifest_bytes = (Path(scratch) / "manifest.json").read_bytes()
            tree = {f"{out}/artifacts/{name}": data, f"{out}/manifest.json": manifest_bytes}
            result = {"status": "succeeded", "manifest": f"{out}/manifest.json"}
        self.files.update(tree)
        self.files[root + "/result.json"] = json.dumps(result).encode()
        files = {path[len(out) + 1:]: {"sha256": _sha(data), "size": len(data)} for path, data in tree.items()}
        body = json.dumps({"schema_version": 1, "files": files}, sort_keys=True, indent=2) + "\n"
        self.files[f"{out}/{remote_placement.MANIFEST_NAME}"] = body.encode()
        printed = _sha(b"not the manifest") if self.corrupt_manifest else _sha(body.encode())
        stdout = (f"{remote_placement.RESULT_MARK}{json.dumps(result)}\n"
                  f"{remote_placement.MANIFEST_MARK}{printed}\n").encode()
        job["state"] = "exited"
        self._exit(directory, 0, stdout)

    listed = ()

    def _shipped(self, root):
        """Entry ids the job's selection.tar.gz makes resolvable on the pod, from its real bytes."""
        import tarfile
        import yaml
        data = self.files[root + "/selection.tar.gz"]
        ids = []
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            names = archive.getnames()
            manifest = json.loads(archive.extractfile("selection.json").read())
            self.selections.append(manifest)
            for name in names:
                parts = name.split("/")
                if len(parts) == 3 and parts[0] == "entries" and parts[2] == "entry.json":
                    ids.append(json.loads(archive.extractfile(name).read())["id"])
                if (len(parts) == 5 and parts[0] == "packs" and parts[2] == "extensions"
                        and parts[3] == "vibecomfy.workflows" and name.endswith((".yaml", ".yml"))):
                    ids += [row["id"] for row in (yaml.safe_load(archive.extractfile(name).read()) or {}).get("entries", [])]
        return ids

    def kill_pod(self):
        """The provider terminates the pod between jobs (spot reclaim, user action)."""
        self.killed.append(self.pod_id)
        self.pods.clear()
        self.files.clear()  # its container disk goes with it
        self._new_pod_state()

    def output_for(self, job):
        """The pod's generated file for a job (an image unless a subclass knows the modality)."""
        return "cpu.png", self.image, "image/png"

    # -- HTTP ----------------------------------------------------------------

    @staticmethod
    def _rest_pod(pod):
        """Expose native REST v2 fields while GraphQL retains its own projection."""
        network = ([] if pod.get("networkVolumeId") is None else [
            {"volumeId": pod["networkVolumeId"], "path": pod["volumeMountPath"]}])
        return {
            "id": pod["id"], "name": pod["name"], "status": pod["desiredStatus"],
            "image": pod["imageName"], "cost": pod["costPerHr"], "disk": 20,
            "gpu": {"id": pod["machine"]["gpuTypeId"], "count": pod["gpuCount"]},
            "dataCenterId": pod["dataCenterId"],
            "mounts": {"network": network},
            "runtime": {"uptime": 1, "ports": [
                {"ip": "203.0.113.1", "private": 22, "public": 2222,
                 "type": "tcp"}]},
        }

    def handle(self, request):
        host, path, method = request.url.host, request.url.path, request.method
        request.read()
        body = (json.loads(request.content)
                if request.content and request.headers.get("content-type", "").split(";", 1)[0] == "application/json"
                else {})
        self.events.append((method, host, path))

        def reply(data, status=200):
            encoded = json.dumps(data).encode()
            return httpx.Response(status, stream=httpx.ByteStream(encoded), request=request,
                                  headers={"Content-Type": "application/json", "Content-Length": str(len(encoded))})
        if host in {"api.runpod.io", "graphql.runpod.io"} and path == "/graphql":
            return reply({"data": self.graphql(body)})
        if host == "api.runpod.io":
            if path.startswith("/v2/network-volumes"):
                return reply({"networkVolumes": [
                    {"id": volume["id"], "name": volume["name"], "size": volume["size"],
                     "dataCenter": volume["dataCenterId"], "type": "STANDARD"} for volume in self._volumes()],
                    "pagination": {"hasNextPage": False, "nextCursor": None}})
            assert path.startswith("/v2/pods"), path
            if method == "DELETE":
                if path.endswith("/" + self.pod_id) and self.pod_id in self.killed:
                    # The provider already terminated this pod: an exact delete finds nothing.
                    self.events.append(("pod-delete-gone", self.pod_id))
                    return reply({}, 404)
                assert path.endswith("/" + self.pod_id) and self.pods
                record = json.loads(self.claim_path.read_text())
                assert record["release_authorized"] is True
                job = record["lease"].get("job")
                assert job is None or job["state"] in {"exited", "cancelled"}, "pod deleted with a live job"
                self.pods.clear()
                self.events.append(("pod-delete", self.pod_id))
                return reply({}, 204)
            assert method == "GET"
            if path == "/v2/pods":
                return reply({"pods": [self._rest_pod(pod) for pod in self.pods],
                              "pagination": {"hasNextPage": False, "nextCursor": None}})
            if not self.pods:
                self.events.append(("pod-404", self.pod_id))
            return reply(self._rest_pod(self.pods[0]) if self.pods else {}, 200 if self.pods else 404)
        if host == "astrid-egress-preflight-8000.proxy.runpod.net":
            return reply({}, 404)
        assert host == self.pod_id + "-8000.proxy.runpod.net", host
        assert "/engines/" not in path and path != "/engine-proxy", "the controller reached a pod engine"
        if path == "/health":
            return reply({"ok": True, "protocol": 1})
        if path == "/jobs" and method == "POST":
            code, stdout = self.command(body["command"])
            self.agent_jobs[body["id"]] = (code, stdout.encode())
            return reply({"id": body["id"]})
        if path.startswith("/jobs/"):
            code, stdout = self.agent_jobs[path.rsplit("/", 1)[1]]
            return reply({"status": "exited", "exit_code": code, "stdout": base64.b64encode(stdout).decode(),
                          "stderr": "", "stdout_offset": len(stdout), "stderr_offset": 0,
                          "stdout_eof": True, "stderr_eof": True})
        if path == "/uploads":
            upload_id = _sha(body["path"].encode())[:32]
            self.agent_jobs[upload_id] = body
            self.files[body["path"]] = b""
            return reply({"id": upload_id, "offset": 0, "complete": False})
        if path.startswith("/uploads/"):
            meta = self.agent_jobs[path.rsplit("/", 1)[1]]
            if method == "PUT":
                self.files[meta["path"]] += request.content
            data = self.files[meta["path"]]
            return reply({"offset": len(data), "complete": len(data) == meta["size"] and _sha(data) == meta["sha256"]})
        if path == "/download-chunk":
            target = body["path"]
            directory, _, name = target.rpartition("/")
            if target.endswith("/out/" + remote_placement.MANIFEST_NAME):
                self.events.append(("fetch-manifest", target.rsplit("/out/", 1)[0]))
            if name == "exit" and directory in self.detached:
                self._advance(directory)  # detached_poll reads status, then exit
            if target not in self.files:
                return reply({}, 400)
            data = self.files[target]
            return reply({"data": base64.b64encode(data[body["offset"]:]).decode(), "offset": body["offset"],
                          "total": len(data), "sha256": _sha(data[body["offset"]:]), "etag": _sha(data)})
        raise AssertionError((method, host, path))


def serve_pod_agent(provider, monkeypatch):
    """Expose the existing HTTP double to the claim's spawned transport too."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_request(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            response = provider.handle(httpx.Request(
                self.command, f"https://{provider.pod_id}-8000.proxy.runpod.net{self.path}",
                headers=dict(self.headers), content=body))
            data = response.read()
            self.send_response(response.status_code)
            self.send_header("Content-Type", response.headers.get("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = handle_request

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    initialize = remote_placement._HttpsOps.__init__

    def loopback(ops, pod_id, token, **kwargs):
        if kwargs.get("base_url") is None:
            kwargs["base_url"] = f"http://127.0.0.1:{server.server_port}"
        initialize(ops, pod_id, token, **kwargs)

    monkeypatch.setattr(remote_placement._HttpsOps, "__init__", loopback)
    return server


def claim_machine(client, *, placement="runpod", idle_seconds=1800, wait_for_capacity=True):
    """Rent through the real claim action before submitting a generation job."""
    from astrid.packs.runpod.target_selection import PaidRunConsent

    facade = GenerationFacade()
    quote = facade.describe(placement=placement, client=client, max_hourly_usd=1, fresh_claim=True)
    consent = PaidRunConsent(
        invocation_id=f"cpu-claim-{time.time_ns()}", offer_digest=None,
        max_usd=1.5, deadline=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        consent=("paid",), preparation_seconds=0, execution_seconds=0, idle_seconds=idle_seconds,
        policy_digest=quote["waiting_policy"]["policy_digest"], max_hourly_usd=1,
        wait_for_capacity=wait_for_capacity)
    result = facade.claim(consent=consent, requested_idle_seconds=idle_seconds,
                          placement=placement, client=client, wait=True)
    if not result.ok:
        raise RuntimeError(str(result.error))
    return result


@pytest.fixture
def journey(tmp_path, monkeypatch, real_runtime, tuple_sources):
    """Runtime, host and the provider fake; yields a small driver for one account."""
    from vibecomfy.workflow import VibeOutput, VibeWorkflow, WorkflowSource
    from vibecomfy.workflow_bundle import emit_bundle

    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "machine"))
    monkeypatch.setenv("ASTRID_MACHINE_POLL_SECONDS", "0.05")
    monkeypatch.setattr("astrid.packs.runpod.managed_sources.ensure_managed_sources", lambda: Path(tuple_sources))
    monkeypatch.setattr("astrid.packs.runpod.managed_sources._pins", lambda: tuple_pins(tuple_sources))
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    folder = tmp_path / "entries" / "cpu-image"
    folder.mkdir(parents=True)
    workflow = VibeWorkflow("cpu-image", WorkflowSource("cpu-image"))
    workflow.add_node("SaveImage", _id="1", uid="sink", filename_prefix="cpu")
    workflow.register_input("filename_prefix", "1", "filename_prefix", "cpu", type="STRING")
    workflow.outputs = [VibeOutput("1", "SaveImage", name="image", artifact_kind="image", mime_type="image/png")]
    (folder / "source.json").write_text(json.dumps({"nodes": [
        {"id": 1, "type": "SaveImage", "inputs": [], "widgets_values": ["cpu"]}], "links": []}))
    emit_bundle(workflow, folder / "workflow.py", {"operation": "authored"})
    (folder / "entry.json").write_text(json.dumps({"id": "cpu-image", "kind": "image", "modes": ["t2i"],
        "bundle": "workflow.py", "needs": [], "binds": {}, "defaults": {}}))

    state = {}

    def start(volume=None, gpu_types=None):
        preferences = {"provider_account_ref": "cpu-fixture", "gpu_types": gpu_types or ["CPU fixture GPU"],
            "image": "runpod/base:1.0.3-dev-fix-pytorch-version-verification-cuda1300-ubuntu2404"
                     "@sha256:24795acee5856a3e6d383e879ccdd53edd25d24ea38d0edab5a1d3718ea385e6",
            "volume": ({"id": None, "name": None, "size_gb": 0, "mount_path": "/workspace"} if volume is None
                       else dict(volume)),
            "idle_timeout_seconds": 1800,
            "credential_ref": "env:RUNPOD_RUNPOD_FAKE_CREDENTIAL", "budget_cap_usd": 2.0}
        target_selection.save_runpod_preferences(preferences)
        claim_path = target_selection.canonical_claim_path("cpu-fixture")
        provider = MachineProviderHTTP(claim_path, tmp_path / "attempts", volume=volume)
        send, send_requests = httpx.Client.send, requests.Session.send

        def provider_response(request):
            try:
                return provider.handle(request)
            except Exception as error:
                (tmp_path / "provider-http-failure.json").write_text(json.dumps({
                    "type": type(error).__name__, "message": str(error)[:1000]}))
                raise

        def http_send(client, request, **kwargs):
            if request.url.host in {"127.0.0.1", "localhost", "::1"}:
                return send(client, request, **kwargs)
            response = provider_response(request)
            if not kwargs.get("stream"):
                response.read()
            return response

        def requests_send(session, request, **kwargs):
            if httpx.URL(request.url).host in {"127.0.0.1", "localhost", "::1"}:
                return send_requests(session, request, **kwargs)
            response = provider_response(httpx.Request(request.method, request.url, headers=request.headers,
                                                       content=request.body))
            result = requests.Response()
            result.status_code, result._content = response.status_code, response.read()
            return result
        connect = socket.socket.connect

        def local_connect(sock, address):
            assert not isinstance(address, tuple) or address[0] in {"127.0.0.1", "localhost", "::1"}
            return connect(sock, address)
        monkeypatch.setattr(httpx.Client, "send", http_send)
        monkeypatch.setattr(requests.Session, "send", requests_send)
        monkeypatch.setattr(socket.socket, "connect", local_connect)
        state["agent_server"] = serve_pod_agent(provider, monkeypatch)

        daemon = real_runtime(support_root=tmp_path / "machine" / "runtime")
        owner = WorkspaceClient(daemon.endpoint, daemon.token)
        client = AstridClient(remote=RemoteAstridClient(owner))
        project = client.projects.create(name="CPU machine", slug="cpu-machine", idempotency_key="project")
        assert project.ok, project.error
        project_id = project.data["project_id"]
        owner.select_project(project_id, idempotency_key="select")
        target_selection.save_runpod_preferences(preferences, client=client)
        packs = Path(__file__).resolve().parents[2] / "astrid" / "packs"
        host = GenericPackHost(pack_roots=[packs / "vibecomfy", packs / "runpod"],
            client=RuntimeProtocolClient(daemon.endpoint, daemon.worker_token), attempt_base=tmp_path / "attempts",
            credential_source={"RUNPOD_RUNPOD_FAKE_CREDENTIAL": "synthetic-only"})
        host.discover()
        host.preflight()
        host.register()
        worker = threading.Thread(target=host.run, kwargs={"poll_seconds": 0.02}, daemon=True)
        worker.start()
        state.update(provider=provider, daemon=daemon, host=host, worker=worker, client=client, owner=owner,
                     project=project_id, claim_path=claim_path, preferences=preferences)
        setup = client.invoke_result("runpod.setup", kind="action", project=None,
            inputs={"placement_policy": json.dumps({"kind": "runpod", "engine": "comfyui",
                                                    "preferences": preferences})},
            wait=True, timeout_seconds=90, poll_seconds=0.02, read_managed_outputs=False)
        assert setup.ok, setup.to_dict()
        return state

    def claim(*, placement="runpod", idle_seconds=1800, wait_for_capacity=True):
        return claim_machine(state["client"], placement=placement, idle_seconds=idle_seconds,
                             wait_for_capacity=wait_for_capacity)

    def image(*, wait=True, invocation=None, placement="runpod"):
        client = state["client"]
        return GenerationFacade().image(entry="cpu-image", placement=placement, client=client,
            project=state["project"], wait=wait)

    def record():
        return json.loads(state["claim_path"].read_text())

    def release():
        result = GenerationFacade().release(engine="comfyui", placement="runpod", client=state["client"], wait=True)
        assert result.ok, result.to_dict()
        return record()

    driver = type("Journey", (), {})()
    driver.start, driver.claim, driver.image = start, claim, image
    driver.record, driver.release, driver.state = record, release, state
    driver.tmp = tmp_path
    try:
        yield driver
    finally:
        provider = state.get("provider")
        if provider is not None:
            (tmp_path / "provider-http-events.json").write_text(json.dumps(provider.events, indent=2, default=str))
            assert not any("/engines/" in str(event) or "/engine-proxy" in str(event) for event in provider.events)
        if "host" in state:
            state["host"]._shutdown.set()
            state["worker"].join(timeout=35)
            assert not state["worker"].is_alive()
            state["host"].shutdown()
            state["daemon"].stop()
        if "agent_server" in state:
            state["agent_server"].shutdown()
            state["agent_server"].server_close()


def _released(provider, record):
    assert record["state"] == "cleanup_complete"
    assert record["cleanup"]["absence"]["exact_get_status"] == 404
    assert not provider.pods


def _await_lease_job_finished(record, *, timeout=60):
    """Bounded wait until the lease's async ``job`` pointer has settled ``exited``.

    The lease ``job`` advances on its own when the pod's job ends (M5a
    ``8f2a12303``), independently of anything a caller does. Settling it before a
    snapshot lets the test keep the whole-record comparison instead of dropping
    the very field that would show a refused release wrongly ending a running job.
    """
    deadline = time.monotonic() + timeout
    while True:
        job = (record().get("lease") or {}).get("job") or {}
        if job.get("state") == "exited":
            return
        assert time.monotonic() < deadline, f"lease job never finished: state={job.get('state')}"
        time.sleep(0.05)


def _machines_json(capsys):
    from astrid.core.machines_cli import main as machines

    capsys.readouterr()
    assert machines(["--json"]) == 0
    return json.loads(capsys.readouterr().out)


def _await_lease_idle_after_reset(provider, record, *, pod_id, operation_id, resets_before):
    """Bounded wait for the deferred reset to settle this exact lease idle.

    Terminal publication returns before cleanup: the reset job runs first,
    then settlement writes the successful last job and the idle state. So a
    stale idle left by the claim, a failed reset, or a reset still blocked
    must not pass: require a job reset recorded after ``resets_before``, a
    ready pod with no active job, and the same pod and operation settled
    idle. A lease released instead (a failed reset) or the deadline fails
    here rather than downstream, so a production fault stays visible.
    """
    deadline = time.monotonic() + 60
    while True:
        current = record()
        lease = current.get("lease") or {}
        reset_ran = any(entry["dirs"] for entry in provider.resets[resets_before:])
        if (current.get("pod_id") == pod_id and current.get("operation_id") == operation_id
                and lease.get("state") == "idle"
                and (lease.get("job") or {}).get("state") == "exited"
                and (lease.get("last_job") or {}).get("outcome") == "success"
                and reset_ran and provider.pod_state == "ready" and provider.active_job is None):
            return current
        assert current.get("state") != "cleanup_complete", (
            f"lease {pod_id} ({operation_id}) ended before idle after reset: "
            f"{lease.get('ended') or lease.get('release_reason')}")
        assert time.monotonic() < deadline, (
            f"deferred reset never settled lease {pod_id} ({operation_id}) idle: "
            f"state={current.get('state')} lease_state={lease.get('state')} "
            f"job={(lease.get('job') or {}).get('state')} "
            f"resets={len(provider.resets) - resets_before} "
            f"pod_state={provider.pod_state} active_job={provider.active_job}")
        time.sleep(0.05)


@pytest.mark.timeout(300)  # measured 80.32 s local, 0fe6d1f3
def test_cold_run_then_warm_second_run_reuses_the_machine(journey):
    j = journey
    s = j.start()
    j.claim()
    provider = s["provider"]
    first = j.image()
    assert first.ok, first.to_dict()
    delivered = deliver_generation(first, client=s["client"], out=j.tmp / "first", project=s["project"])
    assert Path(delivered["image_paths"][0]).read_bytes() == provider.image
    assert provider.deploys == 1
    assert len(provider.kinds("pod_bootstrap.sh")) == 1
    assert len(provider.kinds("engines install comfyui")) == 1
    # The entry is listed from the shipped selection inside the job's one command.
    assert len(provider.kinds("generate list --json")) == 1
    assert len([c for c in provider.kinds("generate list --json") if "tar -xzf" in c]) == 1
    # T5f: the fresh pod's claim takes the template; the job's reset runs after the
    # digest-verified fetch and before settle (the lease is still the job's, not idle).
    claim_reset, job_reset = provider.resets
    assert claim_reset["dirs"] == [] and claim_reset["active"] is None
    (run_dir,) = {e[1] for e in provider.events if e[0] == "fetch-manifest"}
    fetched_at = max(i for i, e in enumerate(provider.events) if e == ("fetch-manifest", run_dir))
    assert job_reset["dirs"][0] == run_dir and job_reset["at"] > fetched_at
    assert job_reset["lease"] != "idle" and job_reset["job"]["state"] == "starting"
    assert job_reset["active"]["run_id"] == run_dir.rsplit("/", 1)[1]
    assert not [path for path in provider.files if path.startswith(run_dir + "/")], "the run directory survived"
    assert not [path for path in provider.files if path.startswith(job_reset["dirs"][1] + "/")]
    record = j.record()
    lease = record["lease"]
    assert lease["state"] == "idle" and lease["job"]["state"] == "exited"
    preparation = lease["preparation"]
    assert preparation["state"] == "prepared"
    assert preparation["storage"] == {"mode": "ephemeral"}
    assert preparation["pod_ready"] == {"entry": None, "ready": True, "found": "absent", "reset": "taken"}
    custody = preparation["custody"]
    assert custody["gpu_type"] == "CPU fixture GPU" and custody["account"] == "cpu-fixture"
    # T5c: the attempt records which machine ran it, and the task listing shows it.
    shown = s["client"].tasks.show(first.task_id)
    machine = shown.data["result"]["machine"]
    assert (machine["placement"], machine["machine"], machine["id"]) == ("runpod", "runpod.runpod", POD)
    assert machine["lease"] == record["operation_id"] and machine["device"] == "CPU fixture GPU"
    from astrid.core.cli.list_narrow import machine_label, render_list_table
    assert machine_label(shown.data) == f"runpod:{POD} (CPU fixture GPU)"
    assert f"runpod:{POD}" in render_list_table([shown.data], total=1, noun="tasks")
    assert custody["digest"].startswith("sha256:")
    # Progress: each poll copied one phase into the controller's attempt file before the job ended.
    assert provider.seen_controller_progress and provider.seen_controller_progress[0]["phase"] in {"align", "submit"}

    jobs_before = list(provider.commands)
    second = j.image()
    assert second.ok, second.to_dict()
    assert provider.deploys == 1, "the warm machine was not reused"
    new = provider.commands[len(jobs_before):]
    assert not [c for c in new if "pod_bootstrap.sh" in c or "engines install" in c]
    assert len([c for c in new if "generate list --json" in c]) == 1  # warm: only the job's own check
    assert len([c for c in new if " generate cpu-image " in c]) == 1
    # A warm job runs no up and no connect: no claim-time reset, the prepared connection only.
    assert not [c for c in new if "ensure_runtime" in c or "astrid-runtime" in c]
    assert len(provider.resets) == 3 and provider.resets[2]["dirs"]
    assert j.record()["lease"]["preparation"]["pod_ready"]["reset"] == "skipped"
    assert j.record()["lease"]["preparation"]["custody"] == custody
    _released(provider, j.release())
    order = [e[0] for e in provider.events if e[0] in {"pod-delete", "pod-404"}]
    assert order[:2] == ["pod-delete", "pod-404"]


@pytest.mark.timeout(300)  # measured 58.78 s local, 0fe6d1f3
def test_resolved_runpod_policy_controls_the_claim_and_warm_hold(journey):
    j = journey
    state = j.start(gpu_types=["gpu-exact"])
    j.claim(placement={"kind": "runpod", "policy": {"gpu_types": ["CPU fixture GPU"]}})
    result = j.image(placement={"kind": "runpod", "policy": {
        "gpu_types": ["CPU fixture GPU"], "idle_timeout_s": 0}})
    assert result.ok, result.to_dict()
    lease = j.record()["lease"]
    assert lease["idle_seconds"] == 0
    assert state["client"].tasks.show(result.task_id).data["result"]["machine"]["idle_timeout_s"] == 0
    assert state["provider"].deploys == 1


@pytest.mark.parametrize("placement", ["runpod", {"kind": "runpod", "policy": {"idle_timeout_s": 300}}],
                         ids=["default", "explicit"])
@pytest.mark.timeout(300)  # measured 71.52 s local, 0fe6d1f3
def test_paid_idle_bound_caps_placement_and_reports_effective_timeout(journey, placement):
    from astrid.sdk.generation import _runpod_operation
    j = journey
    state = j.start()
    j.claim(placement=placement, idle_seconds=30)
    result = j.image(placement=placement)
    assert result.ok, result.to_dict()
    lease = j.record()["lease"]
    assert lease["idle_seconds"] == 30
    machine = state["client"].tasks.show(result.task_id).data["result"]["machine"]
    assert machine["idle_timeout_s"] == 30
    status = _runpod_operation("status", client=state["client"], wait=True)
    assert status.ok, status.to_dict()
    payload = status.raw_result['result']
    payload = payload.get('payload', payload)
    assert payload['target_operation']['lease']['idle_timeout_s'] == 30
    listing = _runpod_operation("ls", client=state["client"], wait=True)
    assert listing.ok, listing.to_dict()
    listing_payload = listing.raw_result['result']
    listing_payload = listing_payload.get('payload', listing_payload)
    assert listing_payload['target_operation']['leases'][0]['lease']['idle_timeout_s'] == 30
    _released(state["provider"], j.release())


@pytest.mark.timeout(300)  # measured 70.68 s local, 0fe6d1f3
def test_overridden_gpu_lease_remains_manageable_with_saved_preferences(journey):
    from astrid.sdk.generation import _runpod_operation
    j = journey
    state = j.start(gpu_types=["gpu-exact"])
    j.claim(placement={"kind": "runpod", "policy": {"gpu_types": ["CPU fixture GPU"]}})
    result = j.image(placement={"kind": "runpod", "policy": {
        "gpu_types": ["CPU fixture GPU"], "idle_timeout_s": 300}})
    assert result.ok, result.to_dict()
    assert j.record()["lease"]["state"] == "idle"
    for operation in ("status", "ls"):
        result = _runpod_operation(operation, client=state["client"], wait=True)
        assert result.ok, result.to_dict()
    _released(state["provider"], j.release())


@pytest.mark.timeout(300)  # measured 56.92 s local, 0fe6d1f3
def test_a_failed_reset_releases_the_pod_instead_of_settling_it(journey, monkeypatch):
    """T5f: the outputs are delivered, but a pod whose reset failed is never left warm."""
    j = journey
    captured = _capture_timing_collectors(monkeypatch)
    s = j.start()
    j.claim()
    provider = s["provider"]
    provider.fail_reset = True  # the release-time reset (the claim's template reset still succeeds)
    first = j.image()
    assert first.ok, first.to_dict()
    delivered = deliver_generation(first, client=s["client"], out=j.tmp / "first", project=s["project"])
    assert Path(delivered["image_paths"][0]).read_bytes() == provider.image
    machine = s["client"].tasks.show(first.task_id).data["result"]["machine"]
    _published_timing_ok(machine["timing"])
    _timing_ok(_completed_timing(captured, machine["timing"]))
    record = j.record()
    _released(provider, record)
    assert record["lease"]["ended"] == "reset_failed" and record["lease"]["job"]["state"] == "exited"
    assert [bool(r["dirs"]) for r in provider.resets] == [False, True]
    order = [e[0] for e in provider.events if e[0] in {"fetch-manifest", "reset", "pod-delete"}]
    assert order[-3:] == ["fetch-manifest", "reset", "pod-delete"]


@pytest.mark.timeout(300)  # measured 68.49 s local, 0fe6d1f3
def test_a_custody_change_refuses_warm_reuse(journey):
    j = journey
    s = j.start(volume=VOLUME)
    j.claim()
    provider = s["provider"]
    first = j.image()
    assert first.ok, first.to_dict()
    preparation = j.record()["lease"]["preparation"]
    assert preparation["storage"]["mode"] == "volume" and preparation["storage"]["mount_id"] == 7
    assert preparation["custody"]["volume"] == {"id": VOLUME["id"], "mount_path": "/workspace",
                                                "cache_device": 64768, "mount_id": 7}
    assert [e for e in provider.events if e[0] == "storage_probe"] == [("storage_probe", "/workspace")]
    # The volume was remounted under the same pod: the pinned mount id differs.
    provider.mount_id = 8
    generations = len(provider.kinds(" generate cpu-image "))
    with pytest.raises(Exception, match=r"custody differs: volume\.mount_id"):
        j.image()
    assert len(provider.kinds(" generate cpu-image ")) == generations, "a job ran on a refused machine"
    _released(provider, j.record())
    assert provider.deploys == 1


# Slow on purpose: measured about 210 s on hosted Lanes; the suite default is 120 s.
@pytest.mark.timeout(400)
def test_cancel_mid_poll_stops_the_job_then_releases(journey):
    j = journey
    s = j.start()
    j.claim()
    provider, client = s["provider"], s["client"]
    started = j.image(wait=False)
    task_id = started.kernel_task_id
    assert task_id, started.to_dict()
    deadline = time.monotonic() + 120
    while not provider.detached or next(iter(provider.detached.values()))["polls"] < 2:
        assert time.monotonic() < deadline, "the generation job never polled twice"
        time.sleep(0.05)
    provider.job_hold.clear()  # keep it running until the cancel lands
    assert client.tasks.cancel(task_id).ok
    # Causes: 80bbf6904, d072cf5da; ruling: machines 05:32 Sat.
    while (record := j.record())["state"] != "claimed" or record["lease"]["state"] != "idle":
        assert time.monotonic() < deadline, "the cancelled machine did not settle idle"
        time.sleep(0.05)
    assert [job["state"] for job in provider.detached.values()] == ["cancelled"]
    assert record["lease"]["last_job"]["outcome"] == "cancelled"
    assert record["lease"]["job"]["state"] == "exited"  # The successful reset is the latest detached job.
    assert provider.pod_state == "ready" and provider.active_job is None
    assert [bool(reset["dirs"]) for reset in provider.resets] == [False, True]
    assert record["pod_id"] == POD and [pod["id"] for pod in provider.pods] == [POD]
    assert provider.deploys == 1
    assert not [event for event in provider.events if event[0] in {"pod-delete", "pod-404"}]
    _released(provider, j.release())
    order = [e[0] for e in provider.events if e[0] in {"detached_cancel", "pod-delete", "pod-404"}]
    assert order[:3] == ["detached_cancel", "pod-delete", "pod-404"]
    assert not any(path.endswith("/out/wrapper-manifest.json") for path in provider.files)


def test_a_bad_mount_mapping_fails_before_install_and_releases(journey):
    j = journey
    s = j.start(volume=VOLUME)
    j.claim()
    provider = s["provider"]
    provider.mount_path = "/mnt/elsewhere"  # the provider maps the volume somewhere else
    with pytest.raises(Exception, match="mount mapping refused before install"):
        j.image()
    assert not provider.kinds("engines install"), "install ran on an unpinned volume"
    assert not [e for e in provider.events if e[0] == "storage_probe"]
    _released(provider, j.record())


# Slow on purpose: two offline journeys plus the kill/replace and the deferred-reset
# settles. Measured 288-293 s local (19 Dec 2026); the local HTTP double's ~392 MiB
# pod transfer dominates, versus about 102 s hosted. 600 keeps ~2x local headroom.
@pytest.mark.timeout(600)
def test_a_killed_pod_ends_its_lease_and_the_next_default_job_claims_fresh(journey, capsys):
    """T5d: liveness before reuse; provider_terminated; a pinned job is refused; astrid machines lists both."""
    j = journey
    s = j.start()
    j.claim()
    provider = s["provider"]
    first_operation = j.record()["operation_id"]
    first_resets = len(provider.resets)
    first = j.image()
    assert first.ok, first.to_dict()
    settled_first = _await_lease_idle_after_reset(provider, j.record, pod_id=POD,
        operation_id=first_operation, resets_before=first_resets)
    assert settled_first["lease"]["state"] == "idle" and provider.deploys == 1
    assert [row["id"] for row in _machines_json(capsys) if row["live"]] == [POD]
    provider.kill_pod()
    # The daemon observes termination before a new explicit claim can replace
    # the ended lease. Exercise that real liveness pass without a job renting.
    s["host"]._target_bindings.observe()
    j.claim()
    replacement = j.record()
    assert replacement["pod_id"] == f"{POD}2"
    replacement_operation = replacement["operation_id"]
    replacement_resets = len(provider.resets)
    second = j.image()
    assert second.ok, second.to_dict()
    assert provider.deploys == 2, "the dead machine was not replaced"
    assert len(provider.kinds("pod_bootstrap.sh")) == 2, "the fresh machine skipped bootstrap"
    machine = s["client"].tasks.show(second.task_id).data["result"]["machine"]
    assert machine["id"] == f"{POD}2" and machine["warm"] is False
    # Deferred reset: the replacement pod's job reset and settlement run
    # after publication. Verify that same pod and operation through reset
    # completion first; the pinned warm run below is reuse and must not
    # start while the reset is blocked, and a failed or stuck reset fails
    # in the wait instead of reaching it.
    settled = _await_lease_idle_after_reset(provider, j.record, pod_id=f"{POD}2",
        operation_id=replacement_operation, resets_before=replacement_resets)
    assert settled["lease"]["state"] == "idle" and settled["pod_id"] == f"{POD}2"
    rows = {row["id"]: row for row in _machines_json(capsys)}
    assert rows[f"{POD}2"]["live"] and rows[f"{POD}2"]["state"] == "idle"
    assert rows[f"{POD}2"]["lease"] == replacement_operation
    assert rows[POD]["live"] is False and rows[POD]["ended"] == "provider_terminated"
    # A job pinned to the dead machine is refused with the reason and the live leases.
    with pytest.raises(Exception, match=rf"no live runpod lease for machine '{POD}' \(ended: provider_terminated\); live leases: {POD}2"):
        GenerationFacade().image(entry="cpu-image", placement={"kind": "runpod", "machine": POD},
            client=s["client"], project=s["project"], wait=True)
    # Pinned to the live one, it runs warm there.
    pinned = GenerationFacade().image(entry="cpu-image", placement={"kind": "runpod", "machine": f"{POD}2"},
        client=s["client"], project=s["project"], wait=True)
    assert pinned.ok and provider.deploys == 2
    _released(provider, j.release())
    rows = {row["id"]: row for row in _machines_json(capsys)}
    assert rows[f"{POD}2"]["ended"] == "explicit" and rows[POD]["ended"] == "provider_terminated"


# -- T5e: the shipped selection ------------------------------------------------

STUDIO_PACK = """schema_version: 3
id: {pack_id}
name: {pack_id}
version: 1.0.0
pack_api: "2.3"
dependencies:
  packs: [vibecomfy]
  python_requirements: [vibecomfy]
documents:
  note:
    format_version: 1
    schema: {{type: object}}
"""
STUDIO_WORKFLOWS = """api: 1
summary: {pack_id} looks.
example: astrid generate image --entry {entry}
effects: none
ready_root: ../../workflows
entries:
  - id: {entry}
    kind: image
    modes: [t2i]
    bundle: look
"""


def _write_workflow_pack(parent, pack_id, entry):
    """A non-core pack with one vibecomfy.workflows entry (a canonical SaveImage bundle)."""
    from vibecomfy.workflow import VibeOutput, VibeWorkflow, WorkflowSource
    from vibecomfy.workflow_bundle import emit_bundle
    pack = parent / pack_id
    (pack / "extensions" / "vibecomfy.workflows").mkdir(parents=True)
    (pack / "pack.yaml").write_text(STUDIO_PACK.format(pack_id=pack_id))
    (pack / "extensions" / "vibecomfy.workflows" / "looks.yaml").write_text(
        STUDIO_WORKFLOWS.format(pack_id=pack_id, entry=entry))
    folder = pack / "workflows" / "look"
    folder.mkdir(parents=True)
    workflow = VibeWorkflow(entry, WorkflowSource(entry))
    workflow.add_node("SaveImage", _id="1", uid="sink", filename_prefix="look")
    workflow.register_input("filename_prefix", "1", "filename_prefix", "look", type="STRING")
    workflow.outputs = [VibeOutput("1", "SaveImage", name="image", artifact_kind="image", mime_type="image/png")]
    (folder / "source.json").write_text(json.dumps({"nodes": [
        {"id": 1, "type": "SaveImage", "inputs": [], "widgets_values": ["look"]}], "links": []}))
    emit_bundle(workflow, folder / "workflow.py", {"operation": "authored"})
    return pack


def _vibecomfy_distribution(monkeypatch):
    # This env runs VibeComfy from PYTHONPATH; a release installs it as a distribution,
    # which the pack validator checks a declared python requirement against.
    from types import SimpleNamespace
    from astrid.core.pack import loader
    real = loader.importlib_metadata.distributions
    monkeypatch.setattr(loader.importlib_metadata, "distributions",
                        lambda: [*real(), SimpleNamespace(metadata={"Name": "vibecomfy"}, version="0.1.0")])


def _install(tmp_path, monkeypatch, pack_id, entry):
    """Install a pack as an active managed source (Plan 06), from a local git repository."""
    from astrid.core.pack import source_setup
    repo = tmp_path / f"{pack_id}-repo"
    repo.mkdir()
    _write_workflow_pack(repo, pack_id, entry)
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True,  # noqa: E731
                                    text=True).stdout.strip()
    git("init", "-q")
    git("add", "-A")
    git("-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", pack_id)
    monkeypatch.setenv("ASTRID_SOURCE_STATE", str(tmp_path / "pack-sources.json"))
    monkeypatch.setenv("ASTRID_SOURCE_DATA", str(tmp_path / "pack-data"))
    source_setup.provision([source_setup.SourceDeclaration(pack_id, str(repo), git("rev-parse", "HEAD"), pack_id)])
    (source,) = source_setup.active_sources()
    return source


@pytest.mark.timeout(300)  # measured 98.81 s local, 0fe6d1f3
def test_an_installed_pack_entry_and_an_as_entry_user_entry_run_on_the_machine(journey, monkeypatch):
    """T5e (a) and (b): the selection ships; the pod resolves both entries from it only."""
    from vibecomfy.entries import entries_dir, import_as_entry
    j = journey
    _vibecomfy_distribution(monkeypatch)
    source = _install(j.tmp, monkeypatch, "studio", "studio-look")
    # (b) a user entry saved the --as-entry way, from a canonical bundle.
    bundle = Path(source.pack_root) / "workflows" / "look" / "workflow.py"
    import_as_entry(bundle, "asentry-look")
    assert (Path(entries_dir()) / "asentry-look" / "entry.json").is_file()
    s = j.start()
    j.claim()
    provider = s["provider"]
    provider.expect_entry = None
    for entry in ("studio-look", "asentry-look", "cpu-image"):
        result = GenerationFacade().image(entry=entry, placement="runpod", client=s["client"],
            project=s["project"], wait=True)
        assert result.ok, (entry, result.to_dict())
    assert [job["entry"] for job in provider.generations] == ["studio-look", "asentry-look", "cpu-image"]
    assert provider.deploys == 1  # one warm machine served all three
    shipped = provider.selections
    # Every job ships the whole active selection, digest-pinned to its Plan 06 source record.
    assert all([row["pack_id"] for row in sel["packs"]] == ["studio"] for sel in shipped)
    pack = shipped[0]["packs"][0]
    assert (pack["revision"], pack["tree_sha256"]) == (source.revision, source.tree_sha256)
    assert "extensions/vibecomfy.workflows/looks.yaml" in pack["files"]
    entries = {sel["entry"]: [row["id"] for row in sel["entries"]] for sel in shipped}
    assert entries["asentry-look"] == ["asentry-look"] and entries["cpu-image"] == ["cpu-image"]
    assert entries["studio-look"] == []  # a pack entry needs no user folder
    _released(provider, j.release())


def test_an_entry_from_a_pack_outside_the_active_selection_is_refused_before_the_claim(journey, monkeypatch):
    """T5e (c): a user-scope pack is not an active source, so it is never shipped or claimed for."""
    j = journey
    _vibecomfy_distribution(monkeypatch)
    loose = j.tmp / "user-packs"
    _write_workflow_pack(loose, "loose", "loose-look")
    monkeypatch.setenv("ASTRID_USER_PACKS", str(loose))
    s = j.start()
    provider = s["provider"]
    with pytest.raises(Exception, match=r"loose-look.*outside the active pack selection"):
        GenerationFacade().image(entry="loose-look", placement="runpod", client=s["client"],
            project=s["project"], wait=True)
    assert provider.deploys == 0 and not s["claim_path"].exists()
    assert not [e for e in provider.events if e[0] == "graphql" and "podFindAndDeployOnDemand" in e[1]]


@pytest.mark.timeout(300)  # measured 58.79 s local, 0fe6d1f3
def test_a_workflow_file_job_runs_on_the_machine_without_a_named_entry(journey):
    """T5g: a one-off workflow file (describe_workflow id 'workflow') is a bundle-only job."""
    j = journey
    s = j.start()
    j.claim()
    provider = s["provider"]
    provider.expect_entry = None
    bundle = j.tmp / "entries" / "cpu-image" / "workflow.py"
    result = GenerationFacade().workflow(workflow=bundle, placement="runpod", client=s["client"],
        project=s["project"], wait=True)
    assert result.ok, result.to_dict()
    (job,) = provider.generations
    assert job["entry"] is None and set(job["execution"]) >= {"python", "companion", "source"}
    assert provider.kinds(" generate workflow --placement local ")
    assert not provider.kinds(" generate cpu-image ")
    assert provider.selections[-1]["entry"] is None and provider.selections[-1]["entries"] == []
    machine = s["client"].tasks.show(result.task_id).data["result"]["machine"]
    assert machine["id"] == POD
    _released(provider, j.release())


@pytest.mark.parametrize("cold_owner", [False, True])
@pytest.mark.timeout(300)  # measured 65.11 s local, 0fe6d1f3
def test_machine_cli_release_binds_requested_id_through_runtime_to_owner(journey, monkeypatch, capsys, cold_owner):
    """A stale CLI journal cannot authorize releasing the host's replacement pod."""
    from contextlib import contextmanager
    from astrid.core import machines_cli
    from astrid.packs.runpod.machine import lease_row
    from astrid.sdk import AstridClient

    j = journey
    state = j.start()
    j.claim()
    result = j.image()
    assert result.ok, result.to_dict()
    # The lease job pointer advances asynchronously as the pod's job ends (M5a
    # 8f2a12303); settle it before the snapshot so the whole-record comparison
    # below cannot race that advance on the same tree.
    _await_lease_job_finished(j.record)
    current = j.record()
    if cold_owner:
        bindings = state["host"]._target_bindings
        bindings.provider.lease_owner.close()
        bindings.provider = bindings.signature = None

    @contextmanager
    def launcher():
        yield state["client"]

    monkeypatch.setattr(AstridClient, "open_from_launcher", launcher)
    # The CLI read happened before the retained owner changed to this pod.
    monkeypatch.setattr(machines_cli, "_leases", lambda: [lease_row({**current, "pod_id": "prior-pod"})])
    assert machines_cli.main(["release", "prior-pod", "--json"]) == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["ok"] is False
    # A refused release must leave the retained owner untouched, compared as the
    # whole record (the lease job pointer has already settled, above).
    assert j.record() == current
    assert state["provider"].deploys == 1 and state["provider"].pods

    monkeypatch.setattr(machines_cli, "_leases", lambda: [lease_row(j.record())])
    assert machines_cli.main(["release", current["pod_id"], "--json"]) == 0
    released = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert released["ok"] is True and released["machine"]["id"] == current["pod_id"]
    _released(state["provider"], j.record())
    assert state["provider"].deploys == 1


@pytest.mark.timeout(300)  # measured 66.47 s local, 0fe6d1f3
def test_machine_cli_keep_then_release_uses_the_retained_owner(journey, monkeypatch, capsys):
    from contextlib import contextmanager
    from astrid.core import machines_cli
    from astrid.packs.runpod.machine import lease_row
    from astrid.sdk import AstridClient

    j = journey
    state = j.start()
    j.claim()
    result = j.image()
    assert result.ok, result.to_dict()
    current = j.record()

    @contextmanager
    def launcher():
        yield state["client"]

    monkeypatch.setattr(AstridClient, "open_from_launcher", launcher)
    monkeypatch.setattr(machines_cli, "_leases", lambda: [lease_row(j.record())])
    monkeypatch.setattr(machines_cli, "_keep_consent_data", lambda machine_id, rate:
                        (None, current["paid_limits"]["offer_digest"]))
    assert machines_cli.main(["keep", current["pod_id"], "--for", "10m", "--max-usd", "1.5", "--json"]) == 0
    kept = json.loads(capsys.readouterr().out.splitlines()[-1])
    after_keep = j.record()
    assert kept["ok"] is True
    assert kept["machine"]["release_at"] == after_keep["lease"]["idle_expires_at"]
    hourly_usd = after_keep["lease"]["hourly_usd"]
    assert after_keep["paid_limits"]["max_usd"] == pytest.approx(min(1.5, 600 * hourly_usd / 3600))
    authorized_at = datetime.fromisoformat(after_keep["paid_limits"]["authorized_at"].replace("Z", "+00:00"))
    assert after_keep["lease"]["paid_expires_at"] <= (authorized_at + timedelta(minutes=10)).timestamp()
    assert after_keep["pod_id"] == current["pod_id"] and state["provider"].deploys == 1

    assert machines_cli.main(["release", current["pod_id"], "--json"]) == 0
    released = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert released["ok"] is True and released["machine"]["state"] == "ended"
    _released(state["provider"], j.record())


@pytest.mark.timeout(300)  # measured 64.58 s local, 0fe6d1f3
def test_machine_cli_claim_then_generate_reuses_pod_and_paid_expiry(journey, monkeypatch, capsys):
    from contextlib import contextmanager
    from astrid.core import machines_cli
    from astrid.packs.runpod.machine import lease_row
    from astrid.sdk import AstridClient

    j = journey
    state = j.start()
    bindings = state["host"]._target_bindings
    # Simulate a running host whose first RunPod request is claim, not setup.
    bindings.provider.lease_owner.close()
    bindings.provider = bindings.signature = None
    opening = []

    @contextmanager
    def launcher(**kwargs):
        opening.append(kwargs)
        yield state["client"]

    monkeypatch.setattr(AstridClient, "open_from_launcher", launcher)
    monkeypatch.setattr(machines_cli, "_leases", lambda: [lease_row(j.record())] if state["claim_path"].exists() else [])
    assert machines_cli.main(["claim", "--max-usd", "1.5", "--max-hourly-usd", "1",
                              "--for", "30m", "--consent", "paid", "--json"]) == 0
    claimed = json.loads(capsys.readouterr().out.splitlines()[-1])
    before = j.record()
    assert opening == [{"start_pack_host": False}]
    assert claimed["machine"]["id"] == POD and claimed["machine"]["state"] == "idle"
    assert claimed["machine"]["release_at"] == before["lease"]["idle_expires_at"]
    assert state["provider"].deploys == 1 and not state["provider"].generations
    result = GenerationFacade().image(entry="cpu-image", placement="runpod", client=state["client"],
        project=state["project"], wait=True)
    assert result.ok, result.to_dict()
    after = j.record()
    assert after["pod_id"] == before["pod_id"] and state["provider"].deploys == 1
    assert after["lease"]["paid_expires_at"] == before["lease"]["paid_expires_at"]
    assert after["lease"]["started_at"] == before["lease"]["started_at"]
    _released(state["provider"], j.release())


@pytest.mark.timeout(300)  # measured 67.6 s local, 0fe6d1f3
def test_machine_claim_quote_after_owner_loss_refuses_without_releasing_custody(journey):
    j = journey
    state = j.start()
    j.claim()
    result = j.image()
    assert result.ok, result.to_dict()
    bindings = state["host"]._target_bindings
    bindings.provider.lease_owner.close()
    bindings.provider = bindings.signature = None
    before = j.record()
    with pytest.raises(Exception, match="target status task failed.*cpupod.*astrid machines"):
        GenerationFacade().describe(placement="runpod", client=state["client"], max_hourly_usd=1, fresh_claim=True)
    assert j.record() == before and state["provider"].pods and state["provider"].deploys == 1
    # Explicit release remains the separately authorized recovery path.
    _released(state["provider"], j.release())


# -- G3 slices 1-2: timing on every job, and one local failure receipt per failed job ---------------------

FRAME = "astrid-generation-failure: "


def _receipts():
    from astrid.packs.runpod import failure_receipt

    root = failure_receipt.failures_root()
    return root, sorted(root.glob("*/failure-receipt.json")) if root.exists() else []


def _newest_receipt():
    from astrid.packs.runpod import failure_receipt

    path = failure_receipt.find_receipt(None)
    assert path is not None, "no failure receipt was written"
    return json.loads(path.read_text(encoding="utf-8"))


def _timing_ok(block):
    assert block["schema"] == "astrid.generation.phase-timing.v1"
    stamps = block["stamps"]
    # Cause: d29f58570; ruling: machines 05:32 Sat.
    assert "capacity_wait_started_at" not in stamps
    assert block["phases"]["capacity_wait"] is None
    assert (stamps["claimed_at"] <= stamps["preparation_ended_at"]
            <= stamps["job_started_at"] <= stamps["job_ended_at"] <= stamps["released_at"])


def _published_timing_ok(block):
    """The block as published: CT-6 defers reset until after terminal
    publication, so it ends at ``job_ended_at`` with no release stamp yet."""
    assert block["schema"] == "astrid.generation.phase-timing.v1"
    stamps = block["stamps"]
    assert "capacity_wait_started_at" not in stamps
    assert block["phases"]["capacity_wait"] is None
    assert "released_at" not in stamps, "release stamp preceded deferred cleanup"
    assert (stamps["claimed_at"] <= stamps["preparation_ended_at"]
            <= stamps["job_started_at"] <= stamps["job_ended_at"])


def _capture_timing_collectors(monkeypatch):
    """Observe the real PhaseTiming collectors the host creates for jobs."""
    from astrid.core.execution import phase_timing

    captured = []

    class _Capturing(phase_timing.PhaseTiming):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            captured.append(self)

    monkeypatch.setattr(phase_timing, "PhaseTiming", _Capturing)
    return captured


def _completed_timing(captured, published):
    """Bounded observation of the same job's collector through deferred
    cleanup: stamps must match the published block, then gain released_at."""
    published_stamps = published["stamps"]
    deadline = time.monotonic() + 60
    while True:
        for collector in captured:
            stamps = collector.block()["stamps"]
            if "released_at" in stamps and all(
                    stamps.get(name) == value for name, value in published_stamps.items()):
                return collector.block()
        assert time.monotonic() < deadline, "deferred cleanup never stamped released_at"
        time.sleep(0.05)


@pytest.mark.timeout(300)  # measured 63.78 s local, 0fe6d1f3
def test_a_successful_job_carries_the_phase_timing_block_and_no_receipt(journey, monkeypatch):
    j = journey
    captured = _capture_timing_collectors(monkeypatch)
    s = j.start()
    j.claim()
    first = j.image()
    assert first.ok, first.to_dict()
    machine = s["client"].tasks.show(first.task_id).data["result"]["machine"]
    _published_timing_ok(machine["timing"])
    assert machine["timing"]["phases"]["collection"]["seconds"] is not None
    assert _receipts()[1] == []
    _timing_ok(_completed_timing(captured, machine["timing"]))
    _released(s["provider"], j.release())


@pytest.mark.timeout(300)  # measured 70.9 s local, 0fe6d1f3
def test_an_execution_failure_writes_a_receipt_and_both_records_carry_timing(journey, monkeypatch):
    from astrid.core._shared import run_logs

    j = journey
    captured = _capture_timing_collectors(monkeypatch)
    s = j.start()
    j.claim()
    s["provider"].job_failure = (1, (FRAME + json.dumps({"code": "generation_failed", "category": "execution"}) + "\n").encode())
    with pytest.raises(Exception):
        j.image()
    receipt = _newest_receipt()
    assert receipt["stage"] == "execution" and receipt["cause"]["exit_code"] == 1
    # Cause: 30795fec8; ruling: machines 05:32 Sat.
    assert receipt["collection"]["state"] == "unavailable"
    assert receipt["collection"]["reason"] == "not_reported"
    assert receipt["collection"]["bytes"] == 0
    assert receipt["collection"]["cap_bytes"] == run_logs.CAP_BYTES
    assert receipt["files"] == []
    _published_timing_ok(receipt["timing"])
    _timing_ok(_completed_timing(captured, receipt["timing"]))
    _released(s["provider"], j.release())


@pytest.mark.timeout(300)  # measured 69.11 s local, 0fe6d1f3
def test_a_pod_validation_exit_writes_a_workflow_validation_receipt(journey):
    j = journey
    s = j.start()
    j.claim()
    s["provider"].job_failure = (3, b"")
    with pytest.raises(Exception):
        j.image()
    receipt = _newest_receipt()
    assert receipt["stage"] == "workflow_validation" and receipt["stage_basis"] == "pod_exit"
    _released(s["provider"], j.release())


@pytest.mark.timeout(300)  # measured 57.97 s local, 0fe6d1f3
def test_a_manifest_digest_mismatch_writes_an_output_collection_receipt(journey):
    j = journey
    s = j.start()
    j.claim()
    s["provider"].corrupt_manifest = True
    with pytest.raises(Exception):
        j.image()
    receipt = _newest_receipt()
    assert receipt["stage"] == "output_collection" and receipt["cause"]["exception"] == "DigestMismatch"
    assert receipt["machine"]["after"] == "released" and receipt["machine"]["release_reason"] == "output_digest_mismatch"
    _released(s["provider"], j.record())


def test_no_stock_writes_a_no_machine_receipt(journey):
    j = journey
    s = j.start()
    s["provider"].no_stock = True
    with pytest.raises(Exception):
        j.claim(wait_for_capacity=False)
    receipt = _newest_receipt()
    assert receipt["stage"] == "no_machine" and receipt["collection"]["state"] == "local_only"
    assert receipt["identity"]["machine_id"] is None


@pytest.mark.timeout(300)  # measured 64.47 s local, 0fe6d1f3
def test_generate_failure_prints_the_journey_receipt(journey, capsys):
    from astrid.core.generation.cli import main as generate

    j = journey
    s = j.start()
    j.claim()
    s["provider"].job_failure = (1, (FRAME + json.dumps({"code": "generation_failed", "category": "execution"}) + "\n").encode())
    with pytest.raises(Exception):
        j.image()
    on_disk = _newest_receipt()
    capsys.readouterr()
    assert generate(["failure", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == on_disk
    _released(s["provider"], j.release())


# -- Deterministic tests for the detached-command port check -------------------

_COLLIDING_TASK_ID = "a" * 10 + "17340" + "b" * 17  # 32 lowercase hex chars


def _detached_with_metadata(metadata, extra=""):
    return (f"/opt/astrid/bin/python -c 'write-active-job' '{json.dumps(metadata)}' "
            f"active-job.json {extra}").strip()


@pytest.mark.parametrize("field", ["task"])
def test_task_id_containing_the_forbidden_port_digits_passes(field):
    assert len(_COLLIDING_TASK_ID) == 32 and "17340" in _COLLIDING_TASK_ID
    text = _detached_with_metadata({"run_id": "run-1", field: _COLLIDING_TASK_ID},
                                   "generate cpu-image --placement local")
    _assert_no_forbidden_port(text)


@pytest.mark.parametrize("field", ["task_id", "kernel_task_id"])
def test_colliding_digits_under_a_task_id_field_fail(field):
    assert len(_COLLIDING_TASK_ID) == 32 and "17340" in _COLLIDING_TASK_ID
    text = _detached_with_metadata({"run_id": "run-1", field: _COLLIDING_TASK_ID},
                                   "generate cpu-image --placement local")
    with pytest.raises(AssertionError):
        _assert_no_forbidden_port(text)


def test_real_port_elsewhere_fails_even_alongside_a_colliding_task_id():
    assert len(_COLLIDING_TASK_ID) == 32 and "17340" in _COLLIDING_TASK_ID
    text = _detached_with_metadata({"task": _COLLIDING_TASK_ID}, "export DOOR_PORT=17340")
    with pytest.raises(AssertionError):
        _assert_no_forbidden_port(text)


def test_port_flag_fails_even_with_a_colliding_task_id():
    assert len(_COLLIDING_TASK_ID) == 32 and "17340" in _COLLIDING_TASK_ID
    text = _detached_with_metadata({"task": _COLLIDING_TASK_ID}, "generate cpu-image --port 8000")
    with pytest.raises(AssertionError):
        _assert_no_forbidden_port(text)


def test_port_in_a_url_fails_even_with_a_colliding_task_id():
    assert len(_COLLIDING_TASK_ID) == 32 and "17340" in _COLLIDING_TASK_ID
    text = _detached_with_metadata({"task": _COLLIDING_TASK_ID}, "curl https://pod.invalid:17340/jobs")
    with pytest.raises(AssertionError):
        _assert_no_forbidden_port(text)


def test_colliding_digits_in_a_wrong_field_fail():
    assert len(_COLLIDING_TASK_ID) == 32 and "17340" in _COLLIDING_TASK_ID
    text = _detached_with_metadata({"run_id": _COLLIDING_TASK_ID})
    with pytest.raises(AssertionError):
        _assert_no_forbidden_port(text)


@pytest.mark.parametrize(("task_id", "expected_len"), [
    ("a" * 9 + "17340" + "b" * 17, 31),
    ("a" * 11 + "17340" + "b" * 17, 33),
    (_COLLIDING_TASK_ID.upper(), 32),
    ("a" * 10 + "17340" + "b" * 16 + "g", 32),
], ids=["31-chars", "33-chars", "uppercase", "non-hex"])
def test_malformed_task_id_containing_the_port_digits_fails(task_id, expected_len):
    assert len(task_id) == expected_len and "17340" in task_id
    with pytest.raises(AssertionError):
        _assert_no_forbidden_port(_detached_with_metadata({"task": task_id}))

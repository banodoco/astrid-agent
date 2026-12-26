"""W1: the RunPod placement wrapper, with the provider and HTTPS stubbed (CPU only)."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from astrid.packs.runpod import remote_placement as rp
from astrid.packs.runpod.remote_placement import (
    Claim,
    Limits,
    RemotePlacement,
    RemotePlacementError,
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("corrupt", [False, True])
def test_put_checked_relies_on_the_real_pod_upload_digest(
        tmp_path, monkeypatch, corrupt, record_property):
    """One upload, no per-file exec, and the pod agent's own digest refusal."""
    import threading
    from types import SimpleNamespace

    from runpod_lifecycle.https import HttpsPodTransport, PodTransportError
    from runpod_lifecycle.pod_agent import AgentServer

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    token = "local-upload-proof-" + "x" * 40
    server = AgentServer(("127.0.0.1", 0), token, tmp_path / "agent")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    transport = HttpsPodTransport("localpod", token,
                                  base_url=f"http://127.0.0.1:{server.server_port}", poll_interval=.01)
    source = tmp_path / "input.tar"
    source.write_bytes(b"the job's verified upload")
    target = tmp_path / "new-parent" / "job-inputs.tar"
    requests, metadata, upload_ids = [], [], []
    request = transport._request

    def transfer(method, path, **kwargs):
        requests.append((method, path))
        if method == "POST" and path == "/uploads":
            metadata.append(dict(kwargs["json"]))
        if corrupt and method == "PUT":
            data = kwargs["content"]
            kwargs["content"] = bytes([data[0] ^ 1]) + data[1:]
        response = request(method, path, **kwargs)
        if method == "POST" and path == "/uploads":
            upload_ids.append(response.json()["id"])
        return response

    monkeypatch.setattr(transport, "_request", transfer)
    ops = SimpleNamespace(put=transport.put,
                          exec=lambda *_args: pytest.fail("upload issued a separate exec"))
    placement = RemotePlacement(SimpleNamespace())
    state = placement.begin_claimed(Claim("localpod", ops, {}), out=tmp_path / "placement",
                                   deadline_seconds=30)
    placement.begin_execution(deadline_seconds=30)
    try:
        if corrupt:
            with pytest.raises(PodTransportError, match="upload verification failed"):
                placement._put_checked(state, source, str(target))
            assert not target.exists()
        else:
            placement._put_checked(state, source, str(target))
            assert target.read_bytes() == source.read_bytes()
        assert metadata == [{"path": str(target), "size": source.stat().st_size,
                             "sha256": _sha(source.read_bytes()), "reserved": False}]
        assert requests.count(("POST", "/uploads")) == 1
        assert sum(method == "PUT" for method, _path in requests) == 1
        assert all(path.startswith("/uploads") for _method, path in requests)
        receipt = json.loads((server.state_dir / f"{upload_ids[0]}.json").read_text())
        assert receipt["sha256"] == _sha(source.read_bytes())
        assert receipt["complete"] is (not corrupt)
        if corrupt:
            assert receipt["error"] == "upload verification or promotion failed"
        record_property("upload_http_requests", len(requests))
    finally:
        transport.disconnect()
        server.shutdown()
        server.server_close()
        thread.join(2)


class FakePod:
    """In-memory pod: a persistent volume (files), an agent and detached jobs."""

    def __init__(self, files: dict[str, bytes], marker: str):
        self.files = files  # shared across claims: the network volume
        self.marker = marker
        self.installed = False
        self.jobs: dict[str, str] = {}
        self.exec_log: list[str] = []
        self.job_log: list[str] = []
        self.put_log: list[str] = []
        # The operations the controller made through this pod, so a test can
        # check the job's one meter against what the machine actually saw.
        self.get_log: list[str] = []
        self.poll_log: list[str] = []
        self.fail_jobs: set[str] = set()  # substrings of commands that exit 1
        self.corrupt_put = False
        self.corrupt_get: str | None = None
        self.corrupt_manifest = False
        #: A test's own rewrite of the bytes the pod reports, applied when the
        #: pod builds the job's one return archive (SP-4).
        self.report_filter = None
        #: A pod whose report the controller cannot read at all.
        self.drop_report = False
        self.cancelled: list[str] = []
        self.listed: list[str] = ["cpu-image"]  # entries the pod's runtime lists as ready
        # The pod's one Runtime (T5f): container-disk state, not the volume.
        self.pod_state = "absent"  # absent | ready; an active job makes it pending
        self.active_job: dict | None = None
        self.template = False
        self.resets: list[dict] = []

    # --- agent surface
    def exec(self, command, timeout=600):
        self.exec_log.append(command)
        if "astrid.runpod.input-cache.v1" in command:
            return self._input_cache(command)
        if "from astrid.core._shared.log_redaction import redact_log" in command:
            import shlex

            argv = shlex.split(command)
            source, destination = argv[-2:]
            if source not in self.files:
                return 1, "", "missing"
            from astrid.core._shared.log_redaction import redact_log

            safe = redact_log(self.files[source].decode("utf-8", errors="replace"))
            self.files[destination] = safe.encode()
            return 0, "", ""
        if command.startswith("rm -f "):
            self.files.pop(command.split(" ", 2)[2].strip("'"), None)
            return 0, "", ""
        if "O_NOFOLLOW" in command and "1048577" in command:
            import base64, shlex
            path = shlex.split(command)[-1]
            if path not in self.files or len(self.files[path]) > 1024 * 1024:
                return 1, "", "invalid receipt"
            return 0, base64.b64encode(self.files[path]).decode() + "\n", ""
        if "pod-state:" in command:
            state = "pending" if self.active_job is not None else self.pod_state
            return 0, f"pod-state:{state}\n", ""
        if command.startswith("rm -rf "):
            gone = command.split(" ", 2)[2].strip("'")
            for path in [p for p in self.files if p.startswith(gone + "/")]:
                del self.files[path]
            return 0, "", ""
        if command.startswith("test -f "):
            path = command.split(" ", 2)[2].strip("'")
            return (0 if path in self.files else 1), "", ""
        if command.startswith("sha256sum "):
            path = command.split(" ", 1)[1].strip("'")
            if path not in self.files:
                return 1, "", "missing"
            return 0, f"{_sha(self.files[path])}  {path}\n", ""
        if "engines status" in command:
            body = {"status": "installed", "health": {"status": "healthy"}} if self.installed else None
            return 0, json.dumps(body) + "\n", ""
        if command.startswith("cat ") or command.startswith("tail "):
            path = command.split()[-1].strip("'")
            return 0, self.files.get(path, b"").decode(), ""
        if "generate list --json" in command:
            return 0, json.dumps([{"id": entry, "ready": True} for entry in self.listed]), ""
        return 0, "", ""

    def put(self, local, remote):
        self.put_log.append(remote)
        data = Path(local).read_bytes()
        received = data + b"X" if self.corrupt_put else data
        if _sha(received) != _sha(data):
            # The pod agent verifies the upload digest before it publishes the file.
            from runpod_lifecycle.https import PodTransportError
            raise PodTransportError("upload verification failed")
        self.files[remote] = received

    def get(self, remote, local):
        self.get_log.append(remote)
        data = self.files[remote]
        if self.corrupt_get and remote.endswith(self.corrupt_get):
            data = data + b"tampered"
        Path(local).write_bytes(data)

    def _return_archive(self, command: str, stdout: str) -> None:
        """The job's own command ends by building its one return archive (SP-4)."""
        import os
        import re

        if "pod_reset" in command or "pod-state:" in command:
            return
        # The job's run folder, as the command names it (``--job <root>/job.json``,
        # the ``ASTRID_JOB=...`` export or the admitted frame's own path).
        match = re.search(r"([^\s\"';]*/job\.json)", command)
        if match is not None:
            self.publish_return_archive(os.path.dirname(match.group(1).rsplit("=", 1)[-1]), stdout)

    def publish_return_archive(self, root: str, stdout: str = "") -> None:
        """SP-4: the job's one archive out — its report, result and declared files.

        A pod builds this at the end of the run, so the controller reads the
        whole job back with one request. ``corrupt_get`` here models a pod whose
        archived bytes disagree with the inventory it wrapped.
        """
        import io
        import tarfile

        out = f"{root}/out"
        text = self.report_filter(stdout) if self.report_filter is not None else stdout
        members = ({} if self.drop_report else {rp.REPORT_NAME: text.encode()})
        members["result.json"] = self.files.get(f"{root}/result.json", b"")
        try:
            inventory = json.loads(self.files[f"{out}/{rp.MANIFEST_NAME}"])["files"]
            selected = {rp.MANIFEST_NAME, "manifest.json"}
            for output in json.loads(self.files[f"{out}/manifest.json"])["outputs"]:
                parent = output["path"]
                children = output.get("entries")
                if children is None:
                    selected.add(parent)
                else:
                    selected.update(f"{parent}/{child['path']}" for child in children)
            # The pod collects its logs before it builds its own ``out`` inventory,
            # so the declared log files travel in the same one archive (production's
            # ``_RETURN_ARCHIVE_SCRIPT`` adds every ``logs/`` row it recorded).
            selected.update(name[len(out) + 1:] for name in self.files
                            if name.startswith(f"{out}/logs/"))
        except (KeyError, ValueError, TypeError):
            # A failed or unreadable run has no result manifest: ship every file.
            selected = {name[len(out) + 1:] for name in self.files if name.startswith(out + "/")}
        for name in sorted(selected):
            data = self.files.get(f"{out}/{name}")
            if data is None:
                continue
            if self.corrupt_get and name.endswith(self.corrupt_get):
                data = data + b"tampered"
            members[f"out/{name}"] = data
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for name, data in members.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        self.files[f"{root}/{rp.RETURN_ARCHIVE_NAME}"] = buffer.getvalue()

    def job_start(self, command):
        self.job_log.append(command)
        job_id = f"{len(self.job_log):032x}"
        directory = f"/workspace/.astrid-jobs/{job_id}"
        rc = 1 if any(marker in command for marker in self.fail_jobs) else 0
        stdout, stderr = "", "boom" if rc else ""
        if "pod_reset reset" in command:
            stdout = self._reset(command, ok=rc == 0)
        elif " generate " in command and "--placement local" in command and rc == 0:
            rc, stderr = self._enter(command, directory)
        if rc == 0:
            if "pod_bootstrap.sh" in command:
                self.files[self.marker] = b"ok"
            if "engines install" in command:
                self.installed = True
            if "action run h3_av.transform" in command:
                stdout = self._transform(command)
            if " generate " in command and "--placement local" in command:
                stdout = self._generate(command)
        self.files[f"{directory}/stdout"] = stdout.encode()
        self.files[f"{directory}/stderr"] = stderr.encode()
        self.jobs[job_id] = rc
        self._return_archive(command, stdout)
        return {"id": job_id, "dir": directory}

    def job_poll(self, job_id):
        self.poll_log.append(job_id)
        return {"id": job_id, "state": "exited", "exit_code": self.jobs[job_id]}

    def _reset(self, command: str, *, ok: bool) -> str:
        """``pod_reset reset``: template (first) or restore+replace, sweep, ready.json."""
        import shlex as _shlex

        argv = _shlex.split(command)
        dirs = [argv[argv.index(flag) + 1] for flag in ("--run-dir", "--job-dir") if flag in argv]
        if not dirs and self.active_job is not None:
            # A redo at the claim: pod_reset reads the folders the stuck job recorded.
            dirs = [self.active_job[key] for key in ("run_dir", "job_dir") if self.active_job.get(key)]
        self.resets.append({"dirs": dirs, "ok": ok, "active": self.active_job})
        if not ok:
            self.pod_state = "absent"
            return json.dumps({"reset": "failed", "error": "RuntimeError: replace refused"}) + "\n"
        for gone in dirs:
            for path in [p for p in self.files if p.startswith(gone + "/")]:
                del self.files[path]
        taken = not self.template
        self.template, self.pod_state, self.active_job = True, "ready", None
        return json.dumps({"reset": "ok", "removed": len(dirs), "template": "taken" if taken else "restored"}) + "\n"

    def _enter(self, command: str, directory: str) -> tuple[int, str]:
        """The generation command's own gate: ready, no pending reset, entry listed."""
        import shlex as _shlex

        assert "ensure_runtime" not in command and "astrid-runtime" not in command, "a warm job ran up/connect"
        assert "export ASTRID_PREPARED_CONNECTION=/root/astrid/prepared-connection.json" in command
        assert "flock -s 9" in command and "ASTRID_RUNTIME_DOOR_PORT=0" in command
        extract = next((row for row in command.splitlines() if row.startswith("tar -xf ")), None)
        if extract is not None:
            # The job's one command extracts the handoff archive before anything reads it.
            import io
            import tarfile
            argv = _shlex.split(extract.removesuffix(" || exit 3"))
            source, root = argv[2], argv[4]
            with tarfile.open(fileobj=io.BytesIO(self.files[source])) as archive:
                for member in archive.getmembers():
                    if member.isfile():
                        self.files[f"{root}/{member.name}"] = archive.extractfile(member).read()
            self.files.pop(source)
        cache = next((row for row in command.splitlines() if "astrid.runpod.input-cache.v1" in row), None)
        if cache is not None:
            # The job's own command publishes this job's freshly uploaded inputs to the claim cache.
            code, _stdout, stderr = self._input_cache(cache.removesuffix(" || exit 3"))
            if code != 0:
                return 3, stderr
        if self.pod_state != "ready" or self.active_job is not None:
            return 75, "the pod is not ready: a reset is pending"
        active = next(row for row in command.splitlines()
                      if row.startswith("/opt/astrid/bin/python -c ") and "active-job.json" in row)
        argv = _shlex.split(active)
        assert argv[4] == '$(dirname $0)', argv[4]  # the job's own agent folder (bash "$d/command.sh")
        self.active_job = {**json.loads(argv[3]), "job_dir": directory}
        line = next(row for row in command.splitlines() if "--placement local" in row)
        entry = _shlex.split(line.split(" > ")[0])[2]
        if entry != "workflow" and entry not in self.listed:
            return 3, f"entry {entry!r} is not listed by the pod's runtime"
        return 0, ""

    def _input_cache(self, command):
        """Run the shipped copy/check code against the fake pod's actual bytes."""
        import shlex
        import tempfile

        argv = shlex.split(command)
        request = json.loads(argv[-1])
        with tempfile.TemporaryDirectory() as temporary:
            roots = {key: (request[key], Path(temporary) / key) for key in ("root", "cache")}
            for key, (remote, local) in roots.items():
                request[key] = str(local)
                for path, data in self.files.items():
                    if path.startswith(remote + "/"):
                        target = local / path[len(remote) + 1:]
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(data)
            argv[-1] = json.dumps(request)
            result = subprocess.run(argv, capture_output=True, text=True)
            for remote, local in roots.values():
                for path in local.rglob("*"):
                    if path.is_file():
                        self.files[f"{remote}/{path.relative_to(local).as_posix()}"] = path.read_bytes()
        return result.returncode, result.stdout, result.stderr

    def job_cancel(self, job_id):
        self.cancelled.append(job_id)
        return {}

    def _transform(self, command: str) -> str:
        parts = command.split()
        out = parts[parts.index("--out") + 1].strip("'")
        candidate = b"candidate-bytes"
        outputs = {
            f"{out}/01-prepare/preparation.json": b'{"status": "prepared"}',
            f"{out}/05-compose/candidate.media": candidate,
            f"{out}/05-compose/composition-manifest.json": json.dumps(
                {"status": "composed", "candidate": {"sha256": _sha(candidate)}}
            ).encode(),
            f"{out}/08-final-receipt.json": b'{"overall_status": "candidate_verified"}',
            f"{out}/operation-state.json": b'{"journal": []}',
            f"{out}/04-run/huge-intermediate.bin": b"not declared",
        }
        self.files.update(outputs)
        result = {
            "status": "candidate_verified",
            "preparation": f"{out}/01-prepare/preparation.json",
            "candidate": f"{out}/05-compose/candidate.media",
            "composition": f"{out}/05-compose/composition-manifest.json",
            "final_receipt": f"{out}/08-final-receipt.json",
            "generated_audio": None,
        }
        prefix = out + "/"
        files = {
            path[len(prefix):]: {"sha256": _sha(data), "size": len(data)}
            for path, data in self.files.items()
            if path.startswith(prefix)
        }
        body = json.dumps({"schema_version": 1, "files": files}, sort_keys=True, indent=2) + "\n"
        if self.corrupt_manifest:
            body = body.replace("candidate", "candidatX", 1)
        self.files[f"{out}/{rp.MANIFEST_NAME}"] = body.encode()
        reported = _sha(body.encode()) if not self.corrupt_manifest else "0" * 64
        return f"{rp.RESULT_MARK}{json.dumps(result)}\n{rp.MANIFEST_MARK}{reported}\n"


def _fake_generate(pod: "FakePod", command: str) -> str:
    """Fake pod-side local run: output tree, result line and digest manifest."""
    import shlex as _shlex

    line = next(row for row in command.splitlines() if "--placement local" in row)
    argv = _shlex.split(line.split(" > ")[0])
    root = argv[argv.index("--job") + 1].rsplit("/", 1)[0]
    out = f"{root}/out"
    pod.files[f"{root}/progress.json"] = b'{"phase": "fetch"}'
    receipt = {"outputs": [{"path": "artifacts/cpu.png", "name": "take", "role": "result",
                            "is_primary": True,
                            "content_hash": "sha256:" + _sha(b"png-bytes"),
                            "bytes": len(b"png-bytes")}]}
    tree = {f"{out}/artifacts/cpu.png": b"png-bytes",
            f"{out}/manifest.json": json.dumps(receipt).encode()}
    pod.files.update(tree)
    files = {path[len(out) + 1:]: {"sha256": _sha(data), "size": len(data)} for path, data in tree.items()}
    body = json.dumps({"schema_version": 1, "files": files}, sort_keys=True, indent=2) + "\n"
    pod.files[f"{out}/{rp.MANIFEST_NAME}"] = body.encode()
    return f"{rp.RESULT_MARK}{json.dumps({'status': 'succeeded'})}\n{rp.MANIFEST_MARK}{_sha(body.encode())}\n"


FakePod._generate = _fake_generate


class FakeProvider:
    def __init__(self, marker: str, volume: dict[str, bytes] | None = None):
        self.volume = volume if volume is not None else {}
        self.marker = marker
        self.claims = 0
        self.releases = 0
        self.existing: set[str] = set()
        self.pods: list[FakePod] = []
        self.claim_kwargs: dict = {}
        self.claim_error: BaseException | None = None
        self.release_error: BaseException | None = None
        self.leak_after_release = False

    def claim(self, spec):
        self.claims += 1
        self.spec = spec
        if self.claim_error is not None:
            raise self.claim_error
        pod = FakePod(self.volume, self.marker)
        # the engine state lives on the volume: remember it across claims
        pod.installed = self.volume.get("__installed__") == b"1"
        self.pods.append(pod)
        pod_id = f"pod-{self.claims}"
        self.existing.add(pod_id)
        kwargs = dict(
            cost_per_hr_eur=0.9, datacenter_id="EUR-NO-1", transport="https", storage_name="storage"
        )
        kwargs.update(self.claim_kwargs)
        return Claim(pod_id=pod_id, ops=pod, identity={"operation_id": f"op-{self.claims}"}, **kwargs)

    def release(self, claim):
        self.releases += 1
        if self.release_error is not None:
            raise self.release_error
        if not self.leak_after_release:
            self.existing.discard(claim.pod_id)
        pod = claim.ops
        self.volume["__installed__"] = b"1" if pod.installed else b""

    def pod_exists(self, pod_id):
        return pod_id in self.existing


@pytest.fixture
def sources(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "sources"
    for directory in rp.SOURCE_DIRS:
        (root / directory).mkdir(parents=True)
        (root / directory / "mod.py").write_text(f"# {directory}\n", encoding="utf-8")
    (root / "src/astrid-agent/runtime.lock.json").write_text('{"source_commit": "1"}', encoding="utf-8")
    from astrid.packs.runpod import managed_sources
    monkeypatch.setattr(managed_sources, "_pins", lambda: {
        d: (f"https://example.invalid/{Path(d).name}", f"{i}" * 40) for i, d in enumerate(rp.SOURCE_DIRS)})
    return root


def _wrapper(provider, sources, **kwargs):
    return RemotePlacement(
        provider, limits=Limits(poll_seconds=0), source_root=sources, sleep=lambda s: None, **kwargs
    )


def _provider(sources, volume=None):
    digest = rp.source_digest(sources)
    return FakeProvider(f"{rp.BOOTSTRAP_ROOT}/{digest}/ok", volume)


def test_bootstrap_archive_and_actual_extract_command_agree_on_source_layout(tmp_path, sources):
    provider = _provider(sources)
    provider.existing.add("pod-1")
    pod = FakePod({}, provider.marker)
    _wrapper(provider, sources).prepare_claimed(Claim("pod-1", pod, {}), out=tmp_path / "out", deadline_seconds=120)
    archive = next(data for path, data in pod.files.items() if path.endswith("sources.tar.gz"))
    work = tmp_path / "unpack"
    work.mkdir()
    (work / "sources.tar.gz").write_bytes(archive)
    # Execute the production extraction command with only the expensive
    # bootstrap body replaced by assertions over the CPU source fixture.
    checks = "\n".join("test -f " + directory + "/mod.py" for directory in rp.SOURCE_DIRS)
    (work / "pod_bootstrap.sh").write_text("set -eu\n" + checks + "\n")
    command = next(command for command in pod.job_log if "pod_bootstrap.sh" in command)
    result = subprocess.run(["bash", "-c", "tar -xzf" + command.split("tar -xzf", 1)[1]],
                            cwd=work, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_prepare_claimed_reuses_bootstrap_install_without_claim_or_transform(tmp_path, sources):
    provider = _provider(sources)
    claim = provider.claim(rp.ClaimSpec())
    wrapper = _wrapper(provider, sources)
    state = wrapper.prepare_claimed(claim, out=tmp_path / "prepare", deadline_seconds=120)
    assert state.claim is claim
    assert provider.claims == 1
    assert provider.releases == 0
    assert [step["step"] for step in state.steps] == ["bootstrap", "install"]
    assert all("h3_av.transform" not in command for command in claim.ops.job_log)
    assert not any("/01-prepare/" in path for path in claim.ops.files)


def test_changed_source_bootstraps_even_when_previous_product_marker_exists(tmp_path, sources):
    old = _provider(sources)
    files = {old.marker: b"ok"}
    (sources / "src/astrid-agent/mod.py").write_text("# new source install payload\n")
    provider = _provider(sources, volume=files)
    assert provider.marker != old.marker
    claim = provider.claim(rp.ClaimSpec())
    _wrapper(provider, sources).prepare_claimed(claim, out=tmp_path / "prepare", deadline_seconds=120)
    assert any("pod_bootstrap.sh" in command for command in claim.ops.job_log)
    assert files[provider.marker] == files[old.marker] == b"ok"


def test_prepare_claimed_install_is_model_free(tmp_path, sources):
    """Plan 32 T5h: a claim installs the engine only; no model flag, no model fetch on the pod."""
    provider = _provider(sources)
    claim = provider.claim(rp.ClaimSpec())
    state = _wrapper(provider, sources).prepare_claimed(claim, out=tmp_path / "prepare", deadline_seconds=120)
    install = next(c for c in claim.ops.job_log if "engines install" in c)
    assert "--model-cache" not in install
    assert not any("fetch" in c or "download" in c for c in claim.ops.job_log)
    assert [step["step"] for step in state.steps] == ["bootstrap", "install"]


def test_prepare_claimed_makes_one_liveness_call_per_admit(tmp_path, sources):
    provider = _provider(sources)
    claim = provider.claim(rp.ClaimSpec())
    seen = []
    original = provider.pod_exists
    provider.pod_exists = lambda pod_id: (seen.append(pod_id), original(pod_id))[1]
    _wrapper(provider, sources).prepare_claimed(claim, out=tmp_path / "one", deadline_seconds=120)
    _wrapper(provider, sources).prepare_claimed(claim, out=tmp_path / "two", deadline_seconds=120)
    assert seen == [claim.pod_id, claim.pod_id]
    assert provider.claims == 1


def test_prepare_claimed_refuses_dead_pod_before_any_pod_work(tmp_path, sources):
    provider = _provider(sources)
    claim = provider.claim(rp.ClaimSpec())
    provider.existing.discard(claim.pod_id)
    with pytest.raises(RemotePlacementError, match="not live"):
        _wrapper(provider, sources).prepare_claimed(claim, out=tmp_path / "out", deadline_seconds=120)
    assert claim.ops.exec_log == [] and claim.ops.job_log == [] and claim.ops.put_log == []


@pytest.mark.parametrize("config_present", [True, False], ids=["all-artifacts", "missing-config"])
def test_install_failure_keeps_redacted_artifacts_and_indexes_registry_config(tmp_path, sources, config_present):
    from astrid.core.generation.engine_custody import engine_log_path

    provider = _provider(sources)
    claim = provider.claim(rp.ClaimSpec())
    pod = claim.ops
    pod.fail_jobs = {"engines install"}
    # Use the production path helpers and realistic JSON/text secrets. The
    # absent registry config must still appear as a missing row in the index.
    root, engine = rp.ENGINE_ROOT, rp.ENGINE_ID
    registry = f"{root}/runtime/out/sessions/{engine}"
    pod.files[engine_log_path(root, engine)] = b"Bearer abc-secret\n"
    pod.files[f"{registry}/daemon.log"] = b"https://user:pass@example.invalid/path\n"
    pod.files[f"{root}/.astrid-engine/session/session.json"] = b'{"owner_id":"private-owner","state":"ready"}'
    if config_present:
        pod.files[f"{registry}/config.json"] = b'{"token":"config-secret"}'
    # The job directory is allocated by the fake at launch; source paths are
    # on the shared pod volume and are read by the remote redaction command.
    with pytest.raises(RemotePlacementError):
        _wrapper(provider, sources).prepare_claimed(claim, out=tmp_path / "out", deadline_seconds=120)

    index_path = tmp_path / "out/logs/index.json"
    index = json.loads(index_path.read_text())
    rows = {row["name"]: row for row in index["logs"]}
    expected = {f"engine.install.{name}" for name in
                ("engine-log", "supervisor-log", "session-marker", "registry-config")}
    assert expected <= rows.keys()
    config_row = rows["engine.install.registry-config"]
    assert config_row["missing"] is (not config_present)
    assert "path" not in config_row
    files = [path for path in (tmp_path / "out/logs").iterdir() if path.is_file() and path.name != "index.json"]
    assert len(files) >= (6 if config_present else 5)  # stdout, stderr, and engine artifacts
    contents = "\n".join(path.read_text() for path in files)
    assert "<redacted>" in contents
    assert "abc-secret" not in contents and "user:pass" not in contents and "private-owner" not in contents
    assert "config-secret" not in contents


def test_volume_is_sized_by_the_job_manifest_rows_not_the_model_lock():
    installation = rp.RunPodInstallation(compatibility={})
    rows = ({"name": "a", "size": 100}, {"name": "b", "size": 23})
    assert installation.model_bytes(rows) == 123
    assert installation.model_bytes(()) == 1  # a warm job needs no model bytes


@pytest.mark.parametrize("exit_code", [0, 1], ids=["stdout", "stderr"])
@pytest.mark.parametrize("as_json", [False, True], ids=["text", "json"])
def test_install_stream_redaction_keeps_files_and_remote_operation_budget(
        tmp_path, sources, monkeypatch, exit_code, as_json):
    provider = _provider(sources)
    claim = provider.claim(rp.ClaimSpec())
    pod = claim.ops
    original = b"https://ghp_abc123@github.com/o/r\nAuthorization: Bearer abc.def.ghi\n"
    source = tmp_path / "install.log"
    source.write_bytes(original)
    start = pod.job_start

    def job_start(command):
        started = start(command)
        pod.jobs[started["id"]] = exit_code
        for stream in ("stdout", "stderr"):
            pod.files[f"{started['dir']}/{stream}"] = source.read_bytes()
        return started

    monkeypatch.setattr(pod, "job_start", job_start)
    counts = dict.fromkeys(("job_start", "job_poll", "job_cancel", "exec", "put", "get"), 0)

    def counted(name, operation):
        def call(*args, **kwargs):
            counts[name] += 1
            return operation(*args, **kwargs)
        return call

    for name in counts:
        monkeypatch.setattr(pod, name, counted(name, getattr(pod, name)))
    state = rp.RemoteRun("redaction", "/unused", tmp_path / "out", claim=claim)
    wrapper = _wrapper(provider, sources)
    if exit_code:
        with pytest.raises(RemotePlacementError) as caught:
            wrapper._run_job(state, "engines install", "engine install")
        output = str(caught.value)
        for stream in ("stdout", "stderr"):
            assert (state.local_out / "logs" / f"engine-install.{stream}").read_bytes() == original
    else:
        output = wrapper._run_job(state, "engines install", "engine install")
    if as_json:
        output = json.dumps({"message": output})
    assert source.read_bytes() == original
    assert all(data == original for path, data in pod.files.items()
               if path.endswith(("/stdout", "/stderr")))
    assert counts == {"job_start": 1, "job_poll": 1, "job_cancel": 0,
                      "exec": 10 if exit_code else 2, "put": 0, "get": 2 if exit_code else 0}
    assert sum("/bin/python -c " in command for command in pod.exec_log) == (4 if exit_code else 0)
    assert "ghp_abc123" not in output and "abc.def.ghi" not in output
    assert "<redacted>" in output


@pytest.mark.parametrize("userinfo", [
    "install-url-token", "alice:install-password", "x-access-token:install-secret", "alice:",
    "alice%40example.test:p%3Ass%2Fword", "install%2Dtoken%40only",
])
def test_install_artifact_redaction_keeps_remote_operation_budget(tmp_path, sources, monkeypatch, userinfo):
    from astrid.core.generation.engine_custody import engine_log_path

    provider = _provider(sources)
    claim = provider.claim(rp.ClaimSpec())
    pod = claim.ops
    pod.fail_jobs = {"engines install"}
    root, engine = rp.ENGINE_ROOT, rp.ENGINE_ID
    registry = f"{root}/runtime/out/sessions/{engine}"
    text = (
        f"https://{userinfo}@github.com/owner/repo "
        f"git+https://{userinfo}@example.test/other git@github.com:owner/repo\n"
    )
    for source in (
        engine_log_path(root, engine), f"{registry}/daemon.log",
        f"{root}/.astrid-engine/session/session.json", f"{registry}/config.json",
    ):
        pod.files[source] = text.encode()
    counts = dict.fromkeys(("job_start", "job_poll", "job_cancel", "exec", "put", "get"), 0)

    def counted(name, operation):
        def call(*args, **kwargs):
            counts[name] += 1
            return operation(*args, **kwargs)
        return call

    for name in counts:
        monkeypatch.setattr(pod, name, counted(name, getattr(pod, name)))
    state = rp.RemoteRun("redaction", "/unused", tmp_path / "out", claim=claim)
    with pytest.raises(RemotePlacementError, match="engine install"):
        _wrapper(provider, sources)._run_job(state, "engines install", "engine install")

    # Existing failure collection: one job, one poll, two stream reads/transfers,
    # plus one redaction, transfer and cleanup for each of the four artifacts.
    assert counts == {"job_start": 1, "job_poll": 1, "job_cancel": 0, "exec": 10, "put": 0, "get": 6}
    assert sum("/bin/python -c " in command for command in pod.exec_log) == 4
    index = json.loads((state.local_out / "logs/index.json").read_text())
    artifacts = [row for row in index["logs"] if row["name"].startswith("engine.install.")]
    assert len(artifacts) == 4
    for row in artifacts:
        assert not row["missing"]
        assert (state.local_out / "logs" / row["file"]).read_text() == (
            "https://<redacted>@github.com/owner/repo "
            "git+https://<redacted>@example.test/other git@github.com:owner/repo\n"
        )


def test_ordinary_connector_uses_only_the_verified_claim_and_existing_https_ops(monkeypatch):
    from tests.packs.runpod.test_worker_preparation import _claim_handle

    record = _claim_handle(
        operation_id="a" * 32, request_name="astrid-product-" + "a" * 32,
        name="astrid-product-" + "a" * 32, transport="https", target_identity_verified=True,
        volume_mount_path="/workspace", https_token_file="/fake/agent.token",
    )
    reads = []
    monkeypatch.setattr(rp, "_read_token", lambda value: reads.append(value) or "fake-only")
    claim = rp.connect_claimed_for_preparation(record)
    assert reads == [record]
    assert isinstance(claim.ops, rp._HttpsOps)
    assert claim.pod_id == record["pod_id"]
    assert claim.identity["provider_account_ref"] == record["provider_account_ref"]
    assert claim.handle == record
    with pytest.raises(RemotePlacementError, match="journal-created"):
        rp.connect_claimed_for_preparation({**record, "request_name": "another-broker"})
    assert reads == [record]


@pytest.mark.parametrize("seconds", [0, -1, float("inf"), float("nan")])
def test_prepare_claimed_refuses_missing_paid_lifetime_without_provider_use(tmp_path, seconds):
    provider = FakeProvider("unused")
    wrapper = _wrapper(provider, None)
    with pytest.raises(RemotePlacementError, match="remaining paid lifetime"):
        wrapper.prepare_claimed(None, out=tmp_path / "prepare", deadline_seconds=seconds)
    assert provider.claims == provider.releases == 0


def test_source_digest_matches_pod_bootstrap_script(sources):
    shell = f"""
set -eu; cd {sources}
for d in {' '.join(rp.SOURCE_DIRS)}; do
  find "$d" -type f -not -path '*/.git/*' -not -name '*.pyc' -not -path '*/__pycache__/*' -print0
done | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -c1-16
"""
    expected = subprocess.run(["bash", "-c", shell], capture_output=True, text=True, check=True).stdout.strip()
    assert rp.source_digest(sources) == expected


def test_manifest_script_matches_what_the_wrapper_checks(tmp_path):
    out = tmp_path / "out"
    (out / "sub").mkdir(parents=True)
    (out / "a.json").write_bytes(b"aa")
    (out / "sub" / "b.bin").write_bytes(b"bbb")
    script = tmp_path / "manifest.py"
    script.write_text(rp._MANIFEST_SCRIPT, encoding="utf-8")
    printed = subprocess.run(
        [sys.executable, "-I", str(script), str(out)], capture_output=True, text=True, check=True
    ).stdout.strip()
    manifest = out / rp.MANIFEST_NAME
    assert printed == rp.MANIFEST_MARK + _sha(manifest.read_bytes())
    files = json.loads(manifest.read_text())["files"]
    assert files["sub/b.bin"] == {"sha256": _sha(b"bbb"), "size": 3}
    assert rp.MANIFEST_NAME not in files


def test_source_archive_carries_git_and_the_one_identity_manifest_the_verifier_reads(tmp_path, sources):
    import tarfile
    (sources / "src/astrid-runtime/.git").mkdir()
    (sources / "src/astrid-runtime/.git/HEAD").write_text("ref")
    (sources / "src/astrid-runtime/.gitignore").write_text("x")
    (sources / "src/astrid-runtime/mod.pyc").write_bytes(b"x")
    archive = rp._build_source_archive(sources, tmp_path / "a.tar.gz")
    with tarfile.open(archive) as tar:
        names = tar.getnames()
        manifest = json.loads(tar.extractfile("src/.pod-source.json").read())
    assert "src/astrid-runtime/.git/HEAD" in names and "src/astrid-runtime/.gitignore" in names
    assert "src/astrid-runtime/mod.pyc" not in names
    # pod_source_identity._verify requires exactly these keys, resolved against root "src".
    assert set(manifest) == {"heads", "runtime_lock_sha256"}
    assert manifest["heads"] == {Path(d).name: f"{i}" * 40 for i, d in enumerate(rp.SOURCE_DIRS)}
    assert set(manifest["heads"]) == {"astrid-agent", "astrid-runtime", "runpod-lifecycle", "VibeComfy"}
    assert manifest["runtime_lock_sha256"] == rp.sha256_file(sources / "src/astrid-agent/runtime.lock.json")


def test_engine_custody_root_is_not_on_the_workspace_fuse_mount():
    """Engine custody needs an owner-only (0700) directory; /workspace is a FUSE mount that ignores mkdir's
    mode, so a custody root under it fails at the first helper with unsafe_path/helper-identity
    (attempt 06). Every pod-side engine root the wrapper hands out must live off that mount.
    """
    from pathlib import PurePosixPath

    def on_workspace(path: str) -> bool:
        return PurePosixPath(path).is_relative_to("/workspace")

    assert not on_workspace(rp.ENGINE_ROOT)
    assert f"ASTRID_ENGINE_ROOT:-{rp.ENGINE_ROOT}}}" in rp.POD_BOOTSTRAP_SCRIPT
    for engine in ("comfyui",):
        assert not on_workspace(f"{rp.ENGINE_BASE}/{engine}")
    assert not on_workspace(rp.RunPodInstallation.root)


# --- one bounded job on one claimed pod (the render worker's parent-owned seam) ---------------


class JobOps:
    """A pod agent whose one job exits after ``polls`` polls (never, when ``polls`` is None)."""

    def __init__(self, polls=1, *, stop_state="cancelled", exit_code=0):
        self.polls_left, self.stop_state, self.exit_code = polls, stop_state, exit_code
        self.cancels: list[str] = []
        self.started: list[str] = []

    def job_start(self, command, *, job_id=None):
        self.started.append(command)
        return {"id": "job-1", "dir": "/jobs/job-1"}

    def job_poll(self, job_id):
        if self.cancels:
            return {"id": job_id, "state": self.stop_state}
        if self.polls_left is not None:
            self.polls_left -= 1
            if self.polls_left <= 0:
                return {"id": job_id, "state": "exited", "exit_code": self.exit_code}
        return {"id": job_id, "state": "running"}

    def job_cancel(self, job_id):
        self.cancels.append(job_id)
        return {"id": job_id, "state": self.stop_state}


def _no_sleep(_seconds):
    return None


def test_run_detached_job_returns_the_exit_record_without_stopping_a_finished_job():
    ops = JobOps(polls=3, exit_code=7)

    started, record = rp.run_detached_job(ops, "render", deadline_seconds=60, sleep=_no_sleep)

    assert started["id"] == "job-1" and record["exit_code"] == 7
    assert ops.cancels == []


def test_run_detached_job_stops_and_confirms_the_job_on_cancellation():
    ops = JobOps(polls=None)
    calls = iter([False, False, True])

    with pytest.raises(rp.JobCancelled):
        rp.run_detached_job(ops, "render", deadline_seconds=60, cancelled=lambda: next(calls), sleep=_no_sleep)

    assert ops.cancels == ["job-1"]


def test_run_detached_job_stops_the_job_when_its_bound_elapses():
    ops = JobOps(polls=None)
    now = [0.0]

    def clock():
        now[0] += 10.0
        return now[0]

    with pytest.raises(rp.JobDeadlineExceeded):
        rp.run_detached_job(ops, "render", deadline_seconds=25, clock=clock, sleep=_no_sleep)

    assert ops.cancels == ["job-1"]


def test_run_detached_job_never_reports_an_unproven_stop_as_a_clean_cancellation():
    ops = JobOps(polls=None, stop_state="running")

    with pytest.raises(rp.JobTerminationUnconfirmed):
        rp.run_detached_job(ops, "render", deadline_seconds=60, cancelled=lambda: True, sleep=_no_sleep)

    assert ops.cancels == ["job-1"]


def test_ship_directory_extracts_a_digest_checked_archive_and_refuses_a_symlink(tmp_path):
    class Pod:
        def put(self, local, remote):
            self.archive = Path(local).read_bytes()
            self.remote = remote

        def exec(self, command, timeout=600):
            self.command = command
            return 0, "", ""

    tree = tmp_path / "tree"
    (tree / "inner").mkdir(parents=True)
    (tree / "inner" / "a.txt").write_text("a")
    pod = Pod()

    digest = rp.ship_directory(pod, tree, "/runs/r1", scratch=tmp_path / "scratch")

    assert digest == _sha(pod.archive)
    assert pod.remote == "/runs/r1.tar.gz" and digest in pod.command and "sha256sum -c" in pod.command
    (tree / "escape").symlink_to("/etc/passwd")
    with pytest.raises(rp.RemotePlacementError, match="symlink"):
        rp.ship_directory(pod, tree, "/runs/r2", scratch=tmp_path / "scratch2")


def test_fetch_file_requires_the_local_copy_to_equal_the_pods_digest(tmp_path):
    class Pod:
        def __init__(self, served):
            self.served = served

        def exec(self, command, timeout=600):
            return 0, _sha(b"pod-bytes") + "  /remote/file\n", ""

        def get(self, remote, local):
            Path(local).write_bytes(self.served)

    assert rp.fetch_file(Pod(b"pod-bytes"), "/remote/file", tmp_path / "ok") == _sha(b"pod-bytes")
    with pytest.raises(rp.DigestMismatch):
        rp.fetch_file(Pod(b"changed-in-transit"), "/remote/file", tmp_path / "bad")
    assert not (tmp_path / "bad").exists()

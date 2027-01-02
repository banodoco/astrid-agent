"""Internal child used by :class:`GenericPackHost` for one capability run.

This module is intentionally tiny: admission, leases, output publication, and
settlement remain in the parent host/runtime.  Only pack runtime code executes
here, under ``ASTRID_INTERNAL_INVOCATION=1``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import runpy
import socket
import stat
import sys
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Mapping

# The child runs under the host-selected Runtime. Import it here so every pack
# action it launches resolves ``sys.modules['runtime_protocol']`` to the host's
# copy (via the launch path the host already selected), never an ambient one.
import runtime_protocol  # noqa: F401

from .worker_admission import _capability_digest, _source_digest_for_roots, _verify_action_admission


def _read_captured_source(fd: int):
    from runtime_protocol.verified_host_launch import canonical

    with os.fdopen(fd, "rb") as channel:
        raw = channel.read(12 * 1024 * 1024 + 1)
    if len(raw) > 12 * 1024 * 1024:
        raise ValueError("external source descriptor exceeds its bound")
    selected = json.loads(raw)
    if canonical(selected) != raw or set(selected) not in (
            {"scope", "selected_profile_digest", "source", "definition"},
            {"scope", "selected_profile_digest", "source", "definition", "snapshot_root"}):
        raise ValueError("invalid private external source descriptor")
    source = selected["source"]
    if selected["definition"] not in source["definitions"] or set(source["contents"]) != set(source["files"]):
        raise ValueError("external source descriptor selection differs")
    contents = {name: base64.b64decode(data, validate=True) for name, data in source["contents"].items()}
    if any(hashlib.sha256(data).hexdigest() != source["files"][name] for name, data in contents.items()):
        raise ValueError("external source descriptor bytes differ")
    if "snapshot_root" in selected:
        from runtime_protocol import platform

        from astrid.core.pack.identity import _EXCLUDED_DIRS, pack_digest

        from .generic_host import _pack_capture_inventory

        root = Path(selected["snapshot_root"])
        if not root.is_absolute() or root.resolve(strict=True) != root or not platform.is_owner_only(root.parent):
            raise ValueError("external snapshot must have private host custody")
        # Compare to the retained Runtime bytes, never a fresh live-source
        # observation. Exclusions match the portable pack-tree-v1 copy.
        expected = {name: data for name, data in contents.items()
                    if not any(part in _EXCLUDED_DIRS for part in Path(name).parts[:-1])
                    and Path(name).name != ".git" and not name.endswith((".pyc", ".pyo"))}
        actual = {path.relative_to(root).as_posix(): path for path, token in _pack_capture_inventory(root).items()
                  if stat.S_ISREG(token[2])}
        if set(actual) != set(expected) or any(actual[name].read_bytes() != data for name, data in expected.items()):
            raise ValueError("external snapshot differs from Runtime-selected bytes")
        pack_digest(root)  # Also enforce the canonical path/entry rules.
    return selected, contents


def _selected_pack_identity(selected) -> tuple[Path, str]:
    source_root = Path(selected["source"]["root"])
    root = Path(selected.get("snapshot_root") or source_root).resolve(strict=True)
    capability_id = selected["definition"].get("capability_id")
    if not capability_id:
        return root, source_root.name
    pack_id, _, name = capability_id.rpartition(".")
    if not pack_id or not name:
        raise ValueError("external command differs from Runtime selection")
    return root, pack_id


def captured_pack_command(selected, argv: list[str]) -> str:
    """Encode a Runtime-selected Python command for the one ``--pack-command`` route."""
    from astrid.core.pack.identity import pack_digest

    # The same canonical identity the importer re-checks: a non-canonical
    # selection root still names its pack, never its path's last segment.
    root, pack_id = _selected_pack_identity(selected)
    control: dict[str, Any] = {"pack_id": pack_id, "root": str(root),
                               "source_digest": pack_digest(root), "argv": list(argv)}
    if "snapshot_root" in selected:
        # The private descriptor binds this copy to its installed owner. Carry
        # that relationship to the existing digest/custody-checked importer.
        entry = {"root": str(root), "source_digest": control["source_digest"]}
        control["map"] = {pack_id: entry}
        control["verified_relocations"] = {
            pack_id: {"original_root": str(Path(selected["source"]["root"]).resolve()), **entry}}
    return json.dumps(control)


def external_pack_command(channel, argv: list[str]) -> str:
    """Encode the descriptor the worker inherits for a folder executor's command.

    A folder executor's source_root names its executor directory, not the pack
    selected by Runtime, so the very descriptor inherited by the worker is
    encoded, including any verified relocation. The channel is rewound for
    the worker; the caller closes it when encoding fails.
    """
    control = captured_pack_command(json.load(channel), argv)
    channel.seek(0)
    return control


def _captured_pack_relocation(record, pack_id: str, pack_root: Path, digest: str):
    """Return the verified relocation for a record the host captured as a byte copy.

    ``_relocate_pack_record`` binds a captured record to its private snapshot and
    keeps the pre-capture record as ``captured_from``. Both roots and the snapshot
    digest are exactly what ``validate_selected_pack_map`` re-checks, so a host
    that already captured names them itself instead of waiting for the inherited
    Runtime descriptor, which a ``--pack-command`` child may not be given.
    """
    original = getattr(record, "captured_from", None)
    source = original.definition.metadata.get("pack_root") if original is not None else None
    if not isinstance(source, str):
        return None
    source_root = Path(source).resolve()
    if source_root == pack_root:
        return None
    entry = {"root": str(pack_root), "source_digest": digest}
    return entry, {pack_id: {"original_root": str(source_root), **entry}}


def pack_command_control(record, pack_root: Path, argv: list[str], *,
                         selected_map=None, relocations=None) -> dict[str, Any]:
    """Encode the host's one ``--pack-command`` control for a selected pack command.

    A byte-copy capture (macOS) makes the private snapshot a second collection
    owning the pack id, so every ``--pack-command`` route must carry the verified
    relocation of that snapshot against the installed pack. The inherited Runtime
    descriptor proves it for the child; a host capture proves it in the control.
    """
    from astrid.core.pack.identity import pack_digest

    pack_root = Path(pack_root)
    pack_id = str(record.definition.metadata.get("source_pack") or pack_root.name)
    digest = pack_digest(pack_root)
    control = {"pack_id": pack_id, "root": str(pack_root), "source_digest": digest, "argv": list(argv)}
    if selected_map is not None:
        control["map"] = dict(selected_map)
        control["verified_relocations"] = dict(relocations or {})
    captured = _captured_pack_relocation(record, pack_id, pack_root, digest)
    if captured is None:
        return control
    entry, relocation = captured
    control["map"] = {**(control.get("map") or {}), pack_id: entry}
    control["verified_relocations"] = {**(control.get("verified_relocations") or {}), **relocation}
    return control


def _selected_pack_relocation(control: Mapping[str, Any], selected, root: Path):
    """Return the selected-pack map and verified relocations for a pack command.

    A Runtime-custodied launch reads the pack from its private snapshot. On hosts
    whose capture copies bytes (macOS) that snapshot is a second collection, so the
    namespace must be told the snapshot is a relocation of the installed pack; the
    inherited Runtime descriptor carries both roots and is that custody proof. A
    control that already carries verified relocations is authoritative; one that
    names a snapshot without them is repaired from the descriptor rather than
    accepted as a second collection.
    """
    selected_map = control.get("map")
    relocations = control.get("verified_relocations")
    if relocations:
        return selected_map, relocations
    if not isinstance(selected, Mapping):
        return selected_map, relocations
    snapshot_root = selected.get("snapshot_root")
    source = selected.get("source")
    source_root = source.get("root") if isinstance(source, Mapping) else None
    if not isinstance(snapshot_root, str) or not isinstance(source_root, str):
        return selected_map, relocations
    original = Path(source_root).resolve()
    if original == root:
        return selected_map, relocations
    entry = {"root": str(root), "source_digest": control["source_digest"]}
    return ({**(selected_map or {}), control["pack_id"]: entry},
            {control["pack_id"]: {"original_root": str(original), **entry}})


def _run_pack_command(encoded: str, *, selected=None, bridge_fd: str | None = None) -> int:
    """Execute live selected source under the same name as a Python action."""
    from astrid.core.pack.identity import pack_digest
    from astrid.core.pack.imports import install_pack_imports, pack_command_args, pack_module_path

    control = json.loads(encoded)
    if (not isinstance(control, dict) or set(control) not in (
            {"pack_id", "root", "source_digest", "argv"},
            {"pack_id", "root", "source_digest", "argv", "map"},
            {"pack_id", "root", "source_digest", "argv", "map", "verified_relocations"})
            or not isinstance(control["argv"], list)
            or any(not isinstance(arg, str) for arg in control["argv"])):
        raise ValueError("invalid selected pack command")
    root = Path(control["root"]).resolve(strict=True)
    if selected is not None and (root, control["pack_id"]) != _selected_pack_identity(selected):
        raise ValueError("external command differs from Runtime selection")
    args = pack_command_args(control["argv"], control["pack_id"], root)
    # This digest belongs to this run, never to an install PIN or old scan.
    if pack_digest(root) != control["source_digest"]:
        raise ValueError("admitted capability source digest changed")
    script = (Path(args[0]) if Path(args[0]).is_absolute() else root / args[0]).resolve()
    module_path, path_names = (pack_module_path(script.relative_to(root))
                               if args[0] not in {"-m", "-c"} else (None, {}))
    selected_map, relocations = _selected_pack_relocation(control, selected, root)
    install_pack_imports(control["pack_id"], root, path_names, source_digest=control["source_digest"],
                         selected_map=selected_map, verified_relocations=relocations)
    bridge = _install_inherited_bridge(bridge_fd) if bridge_fd is not None else None
    try:
        if "-B" in control["argv"]:
            sys.dont_write_bytecode = True
        if args[0] == "-m":
            sys.argv = [args[1], *args[2:]]
            runpy.run_module(args[1], run_name="__main__", alter_sys=True)
        elif args[0] == "-c":
            sys.argv = ["-c", *args[2:]]
            original_main = sys.modules["__main__"]
            command_main = ModuleType("__main__")
            sys.modules["__main__"] = command_main
            try:
                exec(compile(args[1], "<string>", "exec"), command_main.__dict__)
            finally:
                sys.modules["__main__"] = original_main
        else:
            # Turn a pack-relative script into its canonical module identity too.
            module = "astrid.packs." + control["pack_id"] + "." + module_path
            sys.argv = [str(script), *args[1:]]
            runpy.run_module(module, run_name="__main__", alter_sys=True)
        return 0
    finally:
        if bridge is not None:
            bridge.close()


def _install_inherited_bridge(fd: str):
    from astrid.sdk._child_bridge import _install_child_bridge

    channel = socket.socket(fileno=int(fd))
    channel.set_inheritable(False)
    return _install_child_bridge(channel)


def _run_child_command(fd: str | None, encoded: str, *, renderer: bool = False, captured=None) -> int:
    """Run Python command code with its host channel and optional captured source."""
    args = json.loads(encoded)
    if not isinstance(args, list) or not args or any(not isinstance(arg, str) for arg in args):
        raise ValueError("invalid private Python command")
    while args:
        if args[0] in {"-u", "-B"}:
            if args.pop(0) == "-B":
                sys.dont_write_bytecode = True
        elif args[:2] == ["-X", "utf8"]:
            del args[:2]
        else:
            break
    if (not args or args[0].startswith("-") and args[0] not in {"-c", "-m"}
            or args[0] in {"-c", "-m"} and len(args) < 2):
        raise ValueError("unsupported delegating Python command flags")
    if renderer:
        from .remotion_host_session import install_host_remotion_client
        bridge = install_host_remotion_client(fd)
    elif fd is not None:
        bridge = _install_inherited_bridge(fd)
    else:
        bridge = None
    try:
        from ._child_import_receipt import observe_action_entry

        observe_action_entry("worker_entry")
        if captured is not None:
            return _run_pack_command(captured_pack_command(captured[0], json.loads(encoded)), selected=captured[0])
        if args[0] == "-c":
            sys.argv = ["-c", *args[2:]]
            sys.path[0] = ""
            original_main = sys.modules["__main__"]
            command_main = ModuleType("__main__")
            sys.modules["__main__"] = command_main
            try:
                exec(compile(args[1], "<string>", "exec"), command_main.__dict__)
            finally:
                sys.modules["__main__"] = original_main
        elif args[0] == "-m":
            sys.argv = [args[1], *args[2:]]
            sys.path[0] = os.getcwd()
            runpy.run_module(args[1], run_name="__main__", alter_sys=True)
        else:
            sys.argv = args
            sys.path[0] = str(Path(args[0]).resolve().parent)
            runpy.run_path(args[0], run_name="__main__")
        return 0
    finally:
        if bridge is not None:
            bridge.close()


def _json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_value(item) for item in value]
    if is_dataclass(value):
        return _json_value(asdict(value))
    return str(value)


def _request_object(raw: Mapping[str, Any], *, kind: str, capability_id: str) -> Any:
    request = dict(raw)
    if kind == "executor":
        from astrid.core.execution.executor.runner import ExecutorRunRequest

        request.setdefault("executor_id", capability_id)
        return ExecutorRunRequest(**request)
    from astrid.core.execution.orchestrator.runner import OrchestratorRunRequest

    request.setdefault("orchestrator_id", capability_id)
    return OrchestratorRunRequest(**request)


def run(payload_path: str | Path, *, captured=None) -> int:
    payload = json.loads(Path(payload_path).read_text(encoding="utf-8"))
    return _run_payload(payload, captured=captured)


def _run_payload(payload: Mapping[str, Any], *, captured=None) -> int:
    """Execute one admitted capability request and write its result file."""
    if not isinstance(payload, Mapping):
        raise ValueError("capability worker payload must be an object")
    kind = str(payload.get("capability_kind") or "")
    capability_id = str(payload.get("capability_id") or "")
    request_payload = payload.get("request")
    if kind not in {"executor", "orchestrator"} or not capability_id:
        raise ValueError("capability worker payload has invalid capability identity")
    if not isinstance(request_payload, Mapping):
        raise ValueError("capability worker payload request must be an object")

    definition_payload = payload.get("definition")
    admission = payload.get("admission")
    if not isinstance(definition_payload, Mapping) or not isinstance(admission, Mapping):
        raise ValueError("capability worker requires an admitted definition and admission fence")
    if str(definition_payload.get("id") or "") != capability_id:
        raise ValueError("admitted definition does not match capability identity")
    expected_digest = str(admission.get("capability_digest") or "")
    if expected_digest and _capability_digest(definition_payload) != expected_digest:
        raise ValueError("admitted capability definition digest changed")
    expected_version = admission.get("version")
    if expected_version is not None and str(definition_payload.get("version")) != str(expected_version):
        raise ValueError("admitted capability version changed")
    if captured is not None:
        selected, contents = captured
        chosen = selected["definition"]
        source_root = Path(admission["source_root"])
        selected_root = Path(selected.get("snapshot_root") or selected["source"]["root"])
        definition_digest = _capability_digest(definition_payload)
        if "snapshot_root" in selected:
            from astrid.core.execution.executor.schema import validate_executor_definition

            from .generic_host import _relocate_pack_definition

            # The grant still authorizes the original definition. Only the
            # deterministic relocation to its verified byte copy is accepted.
            original = _relocate_pack_definition(validate_executor_definition(definition_payload),
                                                  selected_root, Path(selected["source"]["root"]))
            definition_digest = _capability_digest(original.to_dict())
        if (chosen["capability_kind"] != kind or chosen["capability_id"] != capability_id
                or chosen["definition_digest"] != definition_digest
                or (source_root != selected_root
                    if kind == "executor" else
                    source_root != (Path(selected["source"]["root"]) / chosen["path"]).parent)):
            raise ValueError("external worker definition differs from Runtime selection")
    _verify_action_admission(definition_payload, admission)
    expected_source = str(admission.get("source_digest") or "")
    source_roots = admission.get("source_roots")
    if isinstance(source_roots, (list, tuple)) and source_roots:
        roots = tuple(Path(str(value)).expanduser().resolve() for value in source_roots)
    elif admission.get("source_root"):
        roots = (Path(str(admission["source_root"])).expanduser().resolve(),)
    else:
        roots = ()
    if roots and expected_source and _source_digest_for_roots(roots) != expected_source:
        raise ValueError("admitted capability source digest changed")
    remotion_fd = payload.get("remotion_host_fd")
    if remotion_fd is not None:
        if kind != "executor" or capability_id != "rendering.timeline_visualize" or type(remotion_fd) is not int:
            raise ValueError("invalid inherited renderer lease")
        from .remotion_host_session import install_host_remotion_client
        install_host_remotion_client(remotion_fd)
    if kind == "executor":
        from astrid.core.execution.executor.registry import ExecutorRegistry
        from astrid.core.execution.executor.runner import run_executor

        from astrid.core.execution.executor.schema import validate_executor_definition

        registry = ExecutorRegistry([validate_executor_definition(definition_payload)])
        result = run_executor(_request_object(request_payload, kind=kind, capability_id=capability_id), registry, _admission=admission)
    else:
        from astrid.core.execution.orchestrator.registry import OrchestratorRegistry
        from astrid.core.execution.orchestrator.schema import validate_orchestrator_definition
        from astrid.core.execution.orchestrator.runner import run_orchestrator

        result = run_orchestrator(
            _request_object(request_payload, kind=kind, capability_id=capability_id),
            OrchestratorRegistry([validate_orchestrator_definition(definition_payload)]),
            _captured_source=captured,
        )

    result_path = Path(str(payload["result_path"]))
    result_path.write_text(
        json.dumps(
            {
                "ok": bool(getattr(result, "ok", False)),
                "returncode": getattr(result, "returncode", None),
                "outputs": _json_value(getattr(result, "outputs", {}) or {}),
                "payload": _json_value(getattr(result, "payload", {}) or {}),
                "error": _json_value(getattr(result, "error", None)),
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return 0 if bool(getattr(result, "ok", False)) else 1


_GENERATION_SESSION_FRAME_BYTES = 1048576


def _write_generation_frame(stream: Any, frame: Mapping[str, Any]) -> None:
    data = json.dumps(_json_value(frame), sort_keys=True).encode() + b"\n"
    if len(data) > _GENERATION_SESSION_FRAME_BYTES:
        raise ValueError("generation session frame exceeds its bound")
    stream.write(data)
    stream.flush()


@contextmanager
def _job_streams(log_dir: str | os.PathLike[str] | None):
    """Run one job under its own fd 1/2 and working directory.

    The frame stream is a separate descriptor, and the job's working directory
    is its attempt directory — the same one the per-invocation worker is
    launched in — so a relative declared output lands where the cold route puts
    it. Both are restored before the next job's frame is served.
    """
    directory = Path(log_dir) if log_dir is not None else Path.cwd()
    directory.mkdir(parents=True, exist_ok=True)
    sys.stdout.flush()
    sys.stderr.flush()
    saved = (os.dup(1), os.dup(2))
    previous_cwd = os.getcwd()
    stdout = (directory / ".astrid-job-stdout.log").open("ab", buffering=0)
    stderr = (directory / ".astrid-job-stderr.log").open("ab", buffering=0)
    try:
        os.dup2(stdout.fileno(), 1)
        os.dup2(stderr.fileno(), 2)
        os.chdir(directory)
        yield stdout, stderr
    finally:
        os.chdir(previous_cwd)
        sys.stdout.flush()
        sys.stderr.flush()
        stdout.close()
        stderr.close()
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        os.close(saved[0])
        os.close(saved[1])


@contextmanager
def _job_progress(raw_path: Any):
    """Name this job's progress file for its engine, then restore the parent's.

    The per-invocation worker is launched with the variable already set; the
    retained interpreter serves many jobs, so each job binds its own file here
    and the next job cannot inherit the last one's.
    """
    if not isinstance(raw_path, str) or not raw_path:
        yield
        return
    previous = os.environ.get("ASTRID_PROGRESS_PATH")
    os.environ["ASTRID_PROGRESS_PATH"] = raw_path
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("ASTRID_PROGRESS_PATH", None)
        else:
            os.environ["ASTRID_PROGRESS_PATH"] = previous


def _run_generation_session() -> int:
    """Serve generation jobs on this retained interpreter until the host closes it.

    The host starts this process once, before admission. Each job arrives as one
    frame and is executed in-process, so a warm job starts no Python and no
    executor process; ``frames`` is a duplicate of the real stdout, so job
    output cannot corrupt the control stream.
    """
    frames = os.fdopen(os.dup(1), "wb", 0)
    cancelled = False
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return 0
        try:
            frame = json.loads(line)
        except ValueError:
            _write_generation_frame(frames, {"kind": "error", "error": "generation frame is not JSON"})
            continue
        if not isinstance(frame, Mapping):
            _write_generation_frame(frames, {"kind": "error", "error": "generation frame is not an object"})
            continue
        birth, op = frame.get("birth"), frame.get("op")
        if op is None:
            _write_generation_frame(frames, {"kind": "ready", "pid": os.getpid(), "birth": birth})
            continue
        if op == "close":
            return 0
        if op == "cancel":
            cancelled = True
            _write_generation_frame(frames, {"kind": "cancel_requested", "identity": frame.get("identity"),
                                             "birth": birth})
            continue
        if op != "run":
            _write_generation_frame(frames, {"kind": "error", "birth": birth,
                                             "error": f"unknown generation session op {op!r}"})
            continue
        identity = frame.get("identity")
        if cancelled:
            _write_generation_frame(frames, {"kind": "error", "identity": identity, "birth": birth,
                                             "error": "generation job was cancelled before it started"})
            continue
        payload = frame.get("payload")
        if not isinstance(payload, Mapping):
            _write_generation_frame(frames, {"kind": "error", "identity": identity, "birth": birth,
                                             "error": "generation job payload is not an object"})
            continue
        try:
            with _job_streams(payload.get("log_dir")), _job_progress(payload.get("progress_path")):
                returncode = _run_payload(payload)
        except BaseException:  # noqa: BLE001 - one job's failure is reported as a frame; the loop keeps serving
            import traceback

            detail = traceback.format_exc()
            traceback.print_exc()
            _write_generation_frame(frames, {"kind": "error", "identity": identity, "birth": birth,
                                             "error": "generation job failed: " + detail[-2000:]})
            continue
        _write_generation_frame(frames, {"kind": "result", "identity": identity, "birth": birth,
                                         "returncode": returncode,
                                         "result_path": payload.get("result_path")})


def _run_wan_session_child() -> int:
    """Serve the ``--wan-session`` JSONL control protocol for one managed Wan child.

    ``_ManagedWanChildAdapter`` owns admission, custody and release; this loop binds one
    ``PersistentWan2GPSession`` to the pinned ``shared.api.init`` checkout named in the
    opening frame and relays that session's terminal evidence.  Cancellation arrives as a
    control frame while the native job runs, so each job runs on its own thread and the
    reading loop stays responsive.
    """
    from astrid.packs.wan2gp.local_job import Wan2GPJobError, native_session_factory
    from astrid.packs.wan2gp.src.driver import snapshot_native_outputs
    from astrid.packs.wan2gp.src.persistent import PersistentWan2GPSession

    source = getattr(sys.stdin, "buffer", sys.stdin)
    sink = getattr(sys.stdout, "buffer", sys.stdout)
    write_lock = threading.Lock()

    def emit(frame: Mapping[str, Any]) -> None:
        data = json.dumps(frame, sort_keys=True).encode("utf-8") + b"\n"
        with write_lock:
            sink.write(data)
            sink.flush()

    def read_frame() -> dict[str, Any] | None:
        line = source.readline()
        if not line:
            return None
        frame = json.loads(line)
        if not isinstance(frame, dict):
            raise ValueError("Wan control frame must be an object")
        return frame

    opening = read_frame()
    if opening is None:
        raise ValueError("Wan child received no opening frame")
    birth = opening.get("birth")
    init = opening.get("init")
    root = opening.get("root")
    if (not isinstance(birth, str) or not birth
            or not isinstance(root, str) or not isinstance(init, Mapping)):
        raise ValueError("Wan child opening frame lacks birth, root or init")
    spool = Path(str(init.get("output_dir") or "")).expanduser()
    if not spool.is_absolute():
        raise ValueError("Wan child requires an absolute native spool")
    try:
        factory = native_session_factory({"wan2gp_path": root}, output_dir=spool)
    except Wan2GPJobError as exc:
        # No pinned checkout resolves: refuse before any admission, never guess.
        raise ValueError(str(exc)) from exc
    owner = PersistentWan2GPSession(factory)
    cancel = threading.Event()

    def run_job(identity: dict[str, Any], settings: dict[str, Any]) -> None:
        native_job_id = uuid.uuid4().hex
        emit({"kind": "job_started", "birth": birth, "identity": identity,
              "native_job_id": native_job_id})
        try:
            result = owner.run(settings, attempt_root=spool, cancel=cancel.is_set)
            if result.status != "succeeded":
                raise RuntimeError("; ".join(result.errors) or "native Wan job did not succeed")
            generated = list(result.generated_files)
            snapshots = snapshot_native_outputs(generated, spool)
        except Exception as exc:  # noqa: BLE001 - any native job failure must be reported
            emit({"kind": "error", "birth": birth, "identity": identity,
                  "native_job_id": native_job_id, "error": f"{type(exc).__name__}: {exc}"})
        else:
            emit({"kind": "result", "birth": birth, "identity": identity,
                  "native_job_id": native_job_id,
                  "result": {"success": True, "generated_files": generated, "errors": []},
                  "output_snapshots": snapshots})

    try:
        emit({"kind": "ready", "birth": birth, "pid": os.getpid()})
        while True:
            frame = read_frame()
            if frame is None:
                return 0
            if frame.get("birth") != birth:
                raise ValueError("Wan control frame has a stale birth identity")
            op = frame.get("op")
            if op == "close":
                return 0
            if op == "cancel":
                cancel.set()
                continue
            identity = frame.get("identity")
            settings = frame.get("settings")
            if op != "run" or not isinstance(identity, Mapping) or not isinstance(settings, Mapping):
                raise ValueError("Wan child received an invalid control frame")
            cancel.clear()
            threading.Thread(target=run_job, args=(dict(identity), dict(settings)),
                             daemon=True).start()
    finally:
        try:
            owner.close()
        except Exception:  # noqa: BLE001 - best-effort session close, the relay is ending
            pass


if __name__ == "__main__":
    try:
        captured = None
        if len(sys.argv) >= 3 and sys.argv[1] == "--external-source-fd":
            captured = _read_captured_source(int(sys.argv[2]))
            del sys.argv[1:3]
        if len(sys.argv) in {3, 5} and sys.argv[1] == "--pack-command":
            if len(sys.argv) == 5 and sys.argv[3] != "--child-bridge":
                raise ValueError("invalid selected pack bridge controls")
            raise SystemExit(_run_pack_command(sys.argv[2], selected=captured[0] if captured else None,
                                               bridge_fd=sys.argv[4] if len(sys.argv) == 5 else None))
        if len(sys.argv) == 2 and sys.argv[1] == "--generation-session":
            raise SystemExit(_run_generation_session())
        if len(sys.argv) == 3 and sys.argv[1] == "--python-command" and captured is None:
            raise SystemExit(_run_child_command(None, sys.argv[2]))
        if len(sys.argv) == 4 and sys.argv[1] in {"--child-command", "--renderer-command"}:
            raise SystemExit(_run_child_command(sys.argv[2], sys.argv[3], renderer=sys.argv[1] == "--renderer-command", captured=captured))
        if len(sys.argv) == 2 and sys.argv[1] == "--wan-session":
            raise SystemExit(_run_wan_session_child())
        bridge = None
        if len(sys.argv) == 4 and sys.argv[2] == "--child-bridge":
            bridge = _install_inherited_bridge(sys.argv[3])
        elif len(sys.argv) != 2 or sys.argv[1].startswith("--"):
            raise ValueError("invalid private worker launch controls")
        try:
            raise SystemExit(run(sys.argv[1], captured=captured))
        finally:
            if bridge is not None:
                bridge.close()
    except Exception as exc:
        # Keep traceback on stderr for the host's bounded diagnostic.  The
        # parent never treats a missing/partial result as successful.
        import traceback

        traceback.print_exc()
        raise SystemExit(1) from exc

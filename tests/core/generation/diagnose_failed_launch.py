"""Run explicitly with pytest -s tests/core/generation/diagnose_failed_launch.py."""
import json
import sys
import time

from tests.core.generation.test_engine_custody import (
    custody, native_scratch, session, test_failed_launch_is_drained_and_same_supervisor_can_rerun as _exercise,
)


def _install_failed_launch_stage_trace(client, root, monkeypatch):
    """Fixture-only timing for the real, unwarmed missing-mode invocation."""
    path = root / "failed-launch-stage-timing.json"
    serve = "_serve(json.loads(sys.argv[1]),recipe,int(sys.argv[2]),sys.argv[4])"
    original_argv = custody._supervisor_argv
    parent_events = []
    client._failed_launch_parent_events = parent_events

    def parent_mark(stage):
        if len(parent_events) < 64:
            parent_events.append({
                "stage": "parent." + stage,
                "elapsed_ms": round((time.monotonic() - origin) * 1000, 3),
                "process_cpu_ms": round(time.process_time() * 1000, 3),
            })

    def wrap_parent(name):
        original = getattr(custody, name)
        def wrapped(*args, **kwargs):
            parent_mark(name + ".enter")
            try:
                result = original(*args, **kwargs)
            except BaseException:
                parent_mark(name + ".error")
                raise
            parent_mark(name + ".return")
            return result
        monkeypatch.setattr(custody, name, wrapped)

    for name in ("engine_process_env", "_publish_owner_marker"):
        wrap_parent(name)

    startup = r'''
import time as _trace_clock
_startup_enter = (_trace_clock.monotonic(), _trace_clock.process_time())
_startup_events = []
def startup_mark(stage, sample=None):
    wall, cpu = sample if sample is not None else (
        _trace_clock.monotonic(), _trace_clock.process_time())
    _startup_events.append({
        "stage": stage,
        "elapsed_ms": round((wall - trace_origin) * 1000, 3),
        "process_cpu_ms": round(cpu * 1000, 3),
        "reason": None,
    })
startup_mark("child.code.enter", _startup_enter)
'''
    instrument = r'''
import time
events, owned_labels = list(_startup_events), {}
events[0]["python"] = {
    "isolated": sys.flags.isolated,
    "ignore_environment": sys.flags.ignore_environment,
    "no_user_site": sys.flags.no_user_site,
    "dont_write_bytecode": sys.dont_write_bytecode,
    "pycache_prefix_kind": (
        "none" if sys.pycache_prefix is None else
        "expected_install_prefix"
        if sys.pycache_prefix == str(trace_path.parent / ".astrid-engine" / "pycache")
        else "other"
    ),
}
def mark(stage, reason=None):
    events.append({"stage": stage, "elapsed_ms": round((time.monotonic()-trace_origin)*1000, 3),
                   "reason": custody.engine_reason(reason)})
def traced(stage, function, *args, **kwargs):
    mark(stage+".enter")
    try:
        result = function(*args, **kwargs)
    except BaseException as exc:
        mark(stage+".error", getattr(exc, "reason", None))
        raise
    mark(stage+".return")
    return result
def command_label(argv):
    if list(argv[:2]) == ["git", "rev-parse"]:
        return "git.rev-parse"
    if list(argv[:2]) == ["git", "ls-files"]:
        return "git.ls-files"
    if tuple(argv) == tuple(recipe.start.argv):
        return "engine"
    return "other"
def wrap_method(name):
    original = getattr(custody._Supervisor, name)
    def wrapped(owner, *args, **kwargs):
        return traced(name, original, owner, *args, **kwargs)
    setattr(custody._Supervisor, name, wrapped)
for method in ("service", "source_identity", "health"):
    wrap_method(method)
original_run = custody._Supervisor.run
def run(owner, value, deadline, channel):
    stage = command_label(value["argv"])+".run"
    result = traced(stage, original_run, owner, value, deadline, channel)
    if result["timed_out"]:
        mark(stage+".timed_out")
    return result
custody._Supervisor.run = run
original_spawn = custody._Supervisor.spawn
def spawn(owner, request, **kwargs):
    label = command_label(request.argv)
    owned = traced(label+".spawn", original_spawn, owner, request, **kwargs)
    owned_labels[id(owned)] = label
    return owned
custody._Supervisor.spawn = spawn
original_drain = custody._Supervisor.drain
def drain(owner, owned, deadline):
    label = owned_labels.get(id(owned), "other")
    try:
        return traced(label+".drain", original_drain, owner, owned, deadline)
    finally:
        owned_labels.pop(id(owned), None)
custody._Supervisor.drain = drain
original_send = custody._send
def send(channel, value, deadline):
    if isinstance(value, dict) and "error" in value:
        mark("error_response", value.get("reason"))
        # Flush only after the outcome is determined, before sending it.
        # Preserve the first failure through the healthy rerun and teardown.
        try:
            with trace_path.open("x") as stream:
                json.dump(events, stream)
        except OSError:
            pass
    return original_send(channel, value, deadline)
custody._send = send
mark("supervisor.program-ready")
'''

    def traced_argv(identity, lock_fd, token):
        parent_mark("argv.enter")
        argv = original_argv(identity, lock_fd, token)
        assert argv[:2] == [sys.executable, "-c"] and argv[2] == client._fixture_program
        assert argv[2].count(serve) == 1
        imports = {
            "import json,sys": "import.json_sys",
            "from pathlib import Path": "import.pathlib",
            "from dataclasses import replace": "import.dataclasses",
            "from astrid.core.generation.engine_contracts import StartSpec": "import.contracts",
            "from astrid.core.generation.engine_recipe import load_recipe": "import.recipe",
            "from astrid.core.generation.engine_custody import _serve": "import.custody",
            "from astrid.core.generation import engine_custody as custody": "import.custody_alias",
        }
        lines, seen = [], []
        for line in argv[2].splitlines(keepends=True):
            stage = imports.get(line.rstrip("\n"))
            if line.startswith("base=load_recipe("):
                stage = "recipe.load"
            elif line.startswith("recipe=replace("):
                stage = "recipe.replace"
            if stage is not None:
                lines.append(f"startup_mark({(stage + '.enter')!r})\n")
                seen.append(stage)
            lines.append(line)
            if stage is not None:
                lines.append(f"startup_mark({(stage + '.return')!r})\n")
        assert seen == [*imports.values(), "recipe.load", "recipe.replace"]
        setup = f"trace_path=Path({str(path)!r})\n"
        program = (
            f"trace_origin={origin!r}\n" + startup
            + "".join(lines).replace(serve, setup + instrument + "\n" + serve)
        )
        parent_mark("argv.return")
        return [*argv[:2], program, *argv[3:]]

    monkeypatch.setattr(custody, "_supervisor_argv", traced_argv)
    origin = time.monotonic()
    return path


def test_missing_launch_timing(session, monkeypatch):
    client, _, _, root, _, _ = session
    trace = _install_failed_launch_stage_trace(client, root, monkeypatch)
    try:
        _exercise(session, "missing")
    finally:
        if trace.exists():
            for event in json.loads(trace.read_text()):
                print(event["stage"], event["elapsed_ms"])
        for event in client._failed_launch_parent_events:
            print(event["stage"], event["elapsed_ms"])

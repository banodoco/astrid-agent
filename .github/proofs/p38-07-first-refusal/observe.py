"""Proof-only exception observer. Never import into, or install in, the product.

No product function replacement, process query, poll, wait, signal, census or lock
acquisition. The trace callback receives the original frame before it unwinds.
Only the first refusal is projected; original exceptions propagate unchanged.
"""
import json
import re
import sys
import threading
from pathlib import Path

LIMIT = 128
MAX_BYTES = 65536
BOOT = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
BIRTH = re.compile(r"proc-start-ticks:([0-9]{1,20});boot:(" + BOOT + r");pidns:([1-9][0-9]{0,19})")
ERRORS = {
    "canonical zombie contradicts live census",
    "canonical zombie ancestry contradicts census",
    "unadmitted terminal candidate zombie identity changed",
    "terminal replacement zombie ancestry unresolved",
    "terminal replacement clock or private ancestry unresolved",
    "retained or observed zombie identity changed",
    "unadmitted observed zombie ancestry unresolved",
    "unverified zombie child or private group member",
}
REASONS = {
    "process appeared during census", "process disappeared during census",
    "unverified parent edge", "enumerated process disappeared",
    "dying process is not a zombie witness", "malformed Linux process stat",
    "malformed Linux process topology", "negative Linux process topology",
    "unknown Linux process state", "malformed Linux process status uid",
    "Linux process status uid out of range",
    "Linux PID namespace observation unavailable",
    "Linux effective UID observation unavailable",
    "Linux PID namespace observation malformed",
    "Linux process incarnation, effective UID or topology changed during observation",
    "Linux process incarnation or topology changed across census",
    "Linux process topology interrupted after stat observation",
    "Linux process topology unavailable or changed",
}
STACK = {
    "astrid.core.execution.platform_helpers": {
        "_validate_linux_zombies", "_linux_zombie_ancestry", "_validate_linux_terminal_replacement"},
    "astrid.core.execution.custody_broker": {
        "_check_linux_terminal_census", "_observe_linux_census", "observe_census", "monitor"},
    "astrid.core.execution.process_group": {
        "observe_tree", "_observe_tree", "_validate_linux_final_snapshot", "terminate_tree", "_terminate_tree"},
    "astrid.sdk.host_bootstrap": {"abort"},
    "tests.integrations.test_generic_host_activation_acceptance": {"resident_host"},
}


def number(value):
    if type(value) is not int or not -(2**63) <= value < 2**64:
        raise ValueError("non-numeric field")
    return value


def birth(value):
    if value is None:
        return None
    if type(value) is not str or BIRTH.fullmatch(value) is None:
        raise ValueError("unscoped birth")
    return value


def scope(value, *, clock=False):
    if value is None:
        return None
    if type(value) is not dict:
        raise ValueError("non-dict scope")
    boot = value.get("boot_id")
    if type(boot) is not str or re.fullmatch(BOOT, boot) is None:
        raise ValueError("unrecognized boot")
    result = {"boot_id": boot, "pidns_inode": number(value["pidns_inode"])}
    if clock:
        for key in ("time_ns_inode", "boottime_offset_ns", "clock_ticks_per_second"):
            result[key] = number(value[key])
    return result


def bounded(values):
    if len(values) > LIMIT:
        raise ValueError("projection exceeds bound")
    return values


def pids(values):
    return sorted(number(pid) for pid in bounded(values))


def enum(value, allowed):
    if value is None:
        return None
    if type(value) is not str or value not in allowed:
        raise ValueError("unrecognized text")
    return value


def row(value):
    if value is None:
        return None
    if type(value) is not dict:
        raise ValueError("non-dict row")
    result = {key: number(value[key]) for key in ("pid", "parent_pid", "process_group", "session_id")}
    tick = value["start_ticks"]
    if type(tick) is not str or re.fullmatch(r"[0-9]{1,20}", tick) is None:
        raise ValueError("invalid ticks")
    result.update(start_ticks=tick, kind=enum(value["kind"], {"live", "exited"}),
                  observation=enum(value.get("observation"), {"before-disappearance"}))
    return result


def stack(frame):
    result = []
    while frame is not None and len(result) < 24:
        module = frame.f_globals.get("__name__")
        function = frame.f_code.co_name
        if module in STACK and function in STACK[module]:
            result.append({"module": module, "function": function, "line": frame.f_lineno})
        else:
            result.append({"frame": "omitted"})
        frame = frame.f_back
    return result


def project(frame, error, broker):
    local = frame.f_locals
    process, snapshot, custody = (local[key] for key in ("process", "snapshot", "custody"))
    # Inspect the existing lock only. Never acquire it or widen observation.
    if not custody._lock._is_owned():
        raise ValueError("custody lock not held")
    pid, current_birth = number(local["pid"]), birth(local["birth"])
    known, terminal, owned = (local[key] for key in ("known", "terminal", "owned"))
    handles = local["handles"]
    root_pid = number(process.pid)
    births = {key: birth(value) for key, value in bounded(known).items()}
    # All disposition reads below inspect existing containers. No proof methods
    # (including exited(), poll(), retained_incarnation_exited()) are invoked.
    retained = []
    for member, (matched, handle) in bounded(handles).items():
        member, matched = number(member), birth(matched)
        handle_kind = ("pidfd" if type(handle) is int else
                       "released" if handle is broker._PIDFD_RELEASED else
                       "checked-pid-target" if type(handle) is broker._CheckedPidTarget else "other")
        retained.append({"pid": member, "birth": matched, "handle_kind": handle_kind,
                         "exit_proof_object_present": member in custody._pidfd_exit_proofs,
                         "terminal_birth_matches": custody._pidfd_terminal_births.get(member) == matched,
                         "final_disposition_recorded": (member, matched) in custody._linux_final_dispositions,
                         "checked_terminal_recorded": (member, matched) in custody._linux_checked_terminal})
    terminals = []
    for member, record in bounded(terminal).items():
        terminals.append({"pid": number(member), "birth": birth(record.get("birth_id")),
                          "replacement_birth": birth(record.get("replacement_birth")),
                          "parent_pid": number(record["parent_pid"]),
                          "parent_birth": birth(record.get("parent_birth")),
                          "replacement_clock": scope(record.get("replacement_clock"), clock=True)})
    retired = [{"pid": number(member), "birth": birth(old), "replacement_birth": birth(new)}
               for (member, old), new in bounded(getattr(process, "_astrid_tree_exited", {})).items()]
    clocks = [{"pid": number(member), "birth": birth(matched), "clock": scope(clock, clock=True)}
              for (member, matched), clock in bounded(custody._linux_birth_clocks).items()]
    producer_row = row(snapshot.topology.get(pid))
    live = snapshot.get(pid)
    result = {
        "schema": "p38-07-first-refusal-v1", "status": "captured",
        "custody_lock_owned": True, "error": enum(error.args[0], ERRORS),
        "thread": "main" if threading.current_thread() is threading.main_thread() else "background",
        "stack": stack(frame), "pid": pid, "birth": current_birth,
        "root_pid": root_pid, "root_birth": births.get(root_pid),
        "root_returncode_already_recorded": (None if process.returncode is None else number(process.returncode)),
        "actor_birth": birth(custody._actor_birth),
        "topology_scope": scope(snapshot.topology_scope),
        "topology_clock": scope(snapshot.topology_clock, clock=True),
        "coordinates_match": local["coordinates_match"],
        "producer_row": producer_row,
        "live_row": (None if live is None else {
            "pid": number(live.pid), "parent_pid": number(live.ppid),
            "process_group": number(live.pgid), "session_id": number(live.session),
            "birth": birth(live.birth)}),
        "snapshot_status": enum(snapshot.status, {"complete", "partial", "unavailable"}),
        "snapshot_failure_present": snapshot.failure is not None,
        "memberships": {
            "live": pid in snapshot, "snapshot_exited": pid in snapshot.exited,
            "snapshot_exited_birth": birth(snapshot.exited.get(pid)),
            "supplied_exited": local["exited"] is not None,
            "selected_exited_birth": birth(local["exits"].get(pid)),
            "unverified_parent": pid in snapshot.unverified_parents,
            **{name: {"present": pid in getattr(snapshot, name),
                      "reason": enum(getattr(snapshot, name).get(pid), REASONS)}
               for name in ("unknown", "outside_scope", "identity_unavailable")}},
        "known": [{"pid": number(member), "birth": value} for member, value in births.items()],
        "tree_members": [{"pid": number(member), "birth": birth(value)}
                         for member, value in bounded(getattr(process, "_astrid_tree_members", {})).items()],
        "observed_births": ([{"pid": number(member), "birth": birth(value)}
                             for member, value in bounded(local["observed_members"]).items()]
                            if type(local["observed_members"]) is dict else None),
        "observed_members": pids(local["observed_members"]), "owned": pids(owned),
        "retained": retained, "terminal": terminals, "retired": retired,
        "original_birth_clocks": clocks,
        "private_groups": pids(local["groups"]), "private_sessions": pids(local["sessions"]),
        "launch_group": number(process._astrid_process_group_id),
        "root_original_clock_equals_snapshot": (
            custody._linux_birth_clocks.get((root_pid, births.get(root_pid))) is not None
            and snapshot.topology_clock is not None
            and custody._linux_birth_clocks.get((root_pid, births.get(root_pid))) == snapshot.topology_clock),
        "recorded_census_exited": [{"pid": number(member), "birth": birth(value)}
                                   for member, value in bounded(getattr(process, "_astrid_census_exited", {})).items()],
        "claim_or_command_lifecycle": "not present in allowlisted observation; not queried",
    }
    if type(result["coordinates_match"]) is not bool:
        raise ValueError("non-boolean coordinate predicate")
    return result


class Observer:
    def __init__(self, target, error_type, broker, output):
        self.code, self.error_type, self.broker = target.__code__, error_type, broker
        self.output = Path(output)
        self.seen = False
        self.failed = False
        self.enabled = False
        # Exclusive output creation prevents silently replacing any receipt.
        self.stream = self.output.open("x", encoding="utf-8")

    def trace(self, frame, event, arg):
        if not self.enabled or self.seen or frame.f_code is not self.code:
            return None
        frame.f_trace_lines = False
        frame.f_trace_opcodes = False
        if event == "exception" and isinstance(arg[1], self.error_type):
            self.seen = True  # GIL-held; reserve first event before any I/O.
            try:
                result = project(frame, arg[1], self.broker)
                tb = arg[2]
                origin = tb
                while origin.tb_next is not None:
                    origin = origin.tb_next
                result["direct_raise"] = origin.tb_frame is frame
                if (result["direct_raise"] and
                        result["error"] == "unverified zombie child or private group member"):
                    local = frame.f_locals
                    result["refusal_predicates"] = {
                        "row_missing": local["row"] is None,
                        "coordinates_mismatch": not local["coordinates_match"],
                        "relevant": local["relevant"], "pid_owned": local["pid"] in local["owned"]}
                    if any(type(value) is not bool for value in result["refusal_predicates"].values()):
                        raise ValueError("non-boolean predicate")
                else:
                    result["refusal_predicates"] = None
                encoded = json.dumps(result, sort_keys=True)
                if len(encoded.encode("utf-8")) > MAX_BYTES:
                    raise ValueError("artifact exceeds bound")
            except BaseException:
                # Never dump exception text/locals or interfere with refusal.
                self.failed = True
                encoded = '{"schema":"p38-07-first-refusal-v1","status":"incomplete-or-unsanitizable"}'
            try:
                self.stream.write(encoded + "\n")
                self.stream.flush()
            except BaseException:
                self.failed = True
        return self.trace

    def start(self):
        if sys.gettrace() is not None or threading.gettrace() is not None:
            raise RuntimeError("existing tracing hook")
        self.enabled = True
        threading.settrace(self.trace)  # Future monitor threads; no child-process hook.
        sys.settrace(self.trace)

    def stop(self):
        self.enabled = False
        sys.settrace(None)
        threading.settrace(None)
        if not self.seen:
            self.stream.write('{"schema":"p38-07-first-refusal-v1","status":"nonreproduction-inconclusive"}\n')
        self.stream.close()

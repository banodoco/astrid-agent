"""The Agent's own proof of the update helper protocol (Plan 30 UR-16a).

``main()`` in :mod:`astrid.installer.update_job` is the helper a selected installation
runs: the Runtime writes one JSON request to its standard input and reads one JSON reply
from its standard output. That exchange has one description, the JSON Schema in the
Runtime's ``astrid_runtime/helper_protocol.py``. This repository does not install the
Runtime package, so this file loads that one file by path from ``ASTRID_RUNTIME_CHECKOUT``.

The Runtime repository proves the requests it sends and the replies its own reader acts on
(``tests/test_helper_protocol.py`` there). This file proves the replies this repository's
helper prints: the result replies of its actions, the refusals it answers with exit 1, the
unknown acknowledgement, and everything the schema sorts as malformed.
"""
from __future__ import annotations

import ast
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from types import ModuleType

from jsonschema import Draft202012Validator
import pytest

from astrid.installer import update_job as agent

PROTOCOL_PATH = Path("astrid_runtime") / "helper_protocol.py"
HELPER_SOURCE = Path(agent.__file__).resolve()
AGENT_ROOT = HELPER_SOURCE.parents[2]

# Every enumeration the schema owns, so each one is checked to be a closed set.
_ENUMERATIONS = (
    "RUNTIME_ACTIONS", "HELPER_ACTIONS", "JOB_STATES", "OUTCOME_STATES",
    "RECONCILE_DISPOSITIONS", "JOB_DISPOSITIONS", "ROUTE_DISPOSITIONS", "ROUTE_BLOCKERS",
    "LAUNCH_STATUSES", "UNACKNOWLEDGED_LAUNCH_STATUSES", "ATTEMPT_PHASES", "ATTEMPT_SUBMITS",
    "REFUSAL_REASONS", "UNAVAILABLE_REASONS",
)


def _load_protocol() -> ModuleType:
    """Load ``helper_protocol.py`` by path from ``ASTRID_RUNTIME_CHECKOUT``.

    The file is loaded by path, never imported: it is the Runtime's, and this repository
    neither installs nor depends on the Runtime package.
    """
    configured = os.environ.get("ASTRID_RUNTIME_CHECKOUT", "").strip()
    assert configured, (
        "ASTRID_RUNTIME_CHECKOUT is unset: set it to the astrid-runtime checkout holding "
        f"{PROTOCOL_PATH}, the one description of the update helper exchange."
    )
    path = Path(configured).expanduser() / PROTOCOL_PATH
    assert path.is_file(), (
        f"{path} is missing: ASTRID_RUNTIME_CHECKOUT must name the astrid-runtime checkout "
        "carrying the landed helper protocol (Plan 30 UR-16a)."
    )
    spec = importlib.util.spec_from_file_location("astrid_helper_protocol_by_path", path)
    assert spec is not None and spec.loader is not None, f"{path} cannot be loaded by path"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


protocol = _load_protocol()


def _runtime_checkout() -> Path:
    return Path(os.environ["ASTRID_RUNTIME_CHECKOUT"]).expanduser()


def _reasons(base: type) -> set[str]:
    """`base`'s refusal reason and every subclass's: what this helper refuses with."""
    reasons, pending = set(), [base]
    while pending:
        cls = pending.pop()
        reasons.add(cls.reason)
        pending.extend(cls.__subclasses__())
    return reasons


def _string_values_written_under(source: Path, key: str) -> set[str]:
    """Every string constant `source` writes as the value of `key`.

    Both spellings count: a plain ``{"key": "value"}`` dict entry and a ``key="value"``
    keyword argument. Comparisons and lookups name no new value and are not collected.
    """
    values: set[str] = set()
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Dict):
            written = [(name, value) for name, value in zip(node.keys, node.values)
                       if isinstance(name, ast.Constant) and name.value == key]
        elif isinstance(node, ast.keyword) and node.arg == key:
            written = [(None, node.value)]
        else:
            continue
        values.update(value.value for _name, value in written
                      if isinstance(value, ast.Constant) and isinstance(value.value, str))
    return values


def _dispositions_reconcile_returns(source: Path) -> set[str]:
    """The disposition literals the helper's own ``reconcile`` returns."""
    tree = ast.parse(source.read_text(encoding="utf-8"))
    reconcile = next(node for node in tree.body
                     if isinstance(node, ast.FunctionDef) and node.name == "reconcile")
    values: set[str] = set()
    for node in ast.walk(reconcile):
        if not isinstance(node, ast.Dict):
            continue
        values.update(value.value for name, value in zip(node.keys, node.values)
                      if isinstance(name, ast.Constant) and name.value == "disposition"
                      and isinstance(value, ast.Constant) and isinstance(value.value, str))
    return values


def _run_helper_on_the_wire(payload: dict) -> subprocess.CompletedProcess:
    """Run this checkout's helper the way the Runtime runs it: stdin in, stdout out."""
    script = ("import sys; sys.path[:0]=sys.argv[1:3]; "
              "from astrid.installer.update_job import main; main()")
    return subprocess.run([sys.executable, "-I", "-B", "-c", script, str(AGENT_ROOT), str(_runtime_checkout())],
                          input=json.dumps(payload), text=True, capture_output=True, timeout=300)


def _run_main(monkeypatch, capsys, payload: dict) -> tuple[int, object]:
    """Run the helper's own ``main()`` on `payload`, returning its exit code and printed reply."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    code = 0
    try:
        agent.main()
    except SystemExit as exit_:
        code = exit_.code if exit_.code is not None else 0
    printed = capsys.readouterr().out
    return code, json.loads(printed) if printed.strip() else None


def _raise(error: BaseException):
    def failure(*_args, **_kwargs):
        raise error

    return failure


def test_schema_is_a_json_schema_loaded_by_path_from_the_runtime_checkout():
    Draft202012Validator.check_schema(protocol.SCHEMA)
    assert json.loads(json.dumps(protocol.SCHEMA)) == protocol.SCHEMA
    assert protocol.SCHEMA["$schema"] == protocol.DIALECT
    assert protocol.SCHEMA["$id"] == protocol.SCHEMA_ID
    # The schema must stay outside the workspace contract namespace: a schema under
    # contract/ changes the contract digest and switches off supportsFullV2Commit.
    assert not protocol.SCHEMA_ID.startswith("https://astrid.haus/workspace/")
    assert Path(protocol.__file__).resolve() == (_runtime_checkout() / PROTOCOL_PATH).resolve()


def test_missing_configuration_and_missing_schema_fail_with_a_clear_message(monkeypatch, tmp_path):
    monkeypatch.delenv("ASTRID_RUNTIME_CHECKOUT", raising=False)
    with pytest.raises(AssertionError, match="ASTRID_RUNTIME_CHECKOUT"):
        _load_protocol()

    monkeypatch.setenv("ASTRID_RUNTIME_CHECKOUT", str(tmp_path))
    with pytest.raises(AssertionError, match="astrid_runtime/helper_protocol.py is missing"):
        _load_protocol()


def test_protocol_loads_by_path_without_the_runtime_package(tmp_path):
    # The Agent loads this one file by path, so it must import nothing from astrid_runtime.
    copy = tmp_path / "helper_protocol.py"
    copy.write_bytes(Path(protocol.__file__).read_bytes())
    spec = importlib.util.spec_from_file_location("helper_protocol_by_path", copy)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.validate_reply("availability", {"available": True}) == module.RESULT
    assert module.reply_kind("launch", {"available": True}) == module.MALFORMED


def test_enumerated_sets_are_closed_and_match_the_agent_helper():
    for name in _ENUMERATIONS:
        values = getattr(protocol, name)
        assert values, name
        assert len(set(values)) == len(values), name

    # Actions: the helper answers exactly the schema's list, which the Runtime's own
    # request actions are a strict subset of.
    assert set(protocol.RUNTIME_ACTIONS) < set(protocol.HELPER_ACTIONS)

    # The durable job record and its terminal states.
    assert protocol.JOB_FORMAT == agent.JOB_FORMAT
    assert set(protocol.JOB_STATES) == agent.JOB_STATES
    assert set(protocol.OUTCOME_STATES) < set(protocol.JOB_STATES)

    # The private route outcomes, and the attempts a native launch is identified by.
    assert set(protocol.ROUTE_DISPOSITIONS) == agent._ROUTE_DISPOSITIONS
    assert set(protocol.JOB_DISPOSITIONS) < set(protocol.RECONCILE_DISPOSITIONS)
    assert set(protocol.UNACKNOWLEDGED_LAUNCH_STATUSES) < set(protocol.LAUNCH_STATUSES)
    assert set(protocol.ATTEMPT_PHASES) == agent._ATTEMPT_PHASES
    assert set(protocol.ATTEMPT_SUBMITS) == agent._ATTEMPT_SUBMITS

    # Every reason the helper refuses with, and both it reports as unavailable.
    assert (_reasons(agent._BusyRefusal) | _reasons(agent._UnsupportedServiceManager)
            == set(protocol.REFUSAL_REASONS))
    assert _reasons(agent._UnsupportedServiceManager) == set(protocol.UNAVAILABLE_REASONS)
    assert set(protocol.UNAVAILABLE_REASONS) < set(protocol.REFUSAL_REASONS)

    # Formats the schema writes inline are this helper's own constants.
    route = protocol.SCHEMA["$defs"]["routeDisposition"]["properties"]["format"]["const"]
    proof = protocol.SCHEMA["$defs"]["job"]["properties"]["bootstrap_proof"]["properties"]["format"]["const"]
    assert route == agent.ROUTE_DISPOSITION_FORMAT
    assert proof == agent.BOOTSTRAP_PROOF_FORMAT


def test_every_value_the_helper_writes_is_named_by_the_schema():
    # The helper writes these literals itself; a new one is a protocol change until the
    # schema names it, which is what these equalities fail on.
    assert _string_values_written_under(HELPER_SOURCE, "launch_status") == set(protocol.LAUNCH_STATUSES)
    assert _string_values_written_under(HELPER_SOURCE, "blocker") == set(protocol.ROUTE_BLOCKERS)
    assert _dispositions_reconcile_returns(HELPER_SOURCE) == set(protocol.RECONCILE_DISPOSITIONS)
    assert (_string_values_written_under(HELPER_SOURCE, "disposition")
            <= set(protocol.RECONCILE_DISPOSITIONS) | set(protocol.ROUTE_DISPOSITIONS))
    assert _string_values_written_under(HELPER_SOURCE, "phase") <= set(protocol.ATTEMPT_PHASES)
    assert _string_values_written_under(HELPER_SOURCE, "submit") <= set(protocol.ATTEMPT_SUBMITS)


def test_availability_reply_this_helper_prints_is_a_result():
    result = _run_helper_on_the_wire({"action": "availability"})
    assert result.returncode == 0, result.stderr

    reply = json.loads(result.stdout)
    assert protocol.validate_reply("availability", reply) == protocol.RESULT
    assert protocol.reply_kind("availability", reply) == protocol.RESULT
    assert reply["actions"] == list(agent.SUPPORTED_ACTIONS)
    if not reply["available"]:
        # The two reasons the schema names for an installation that cannot update itself.
        assert reply["reason"] in protocol.UNAVAILABLE_REASONS


def test_unknown_action_this_helper_prints_is_malformed():
    result = _run_helper_on_the_wire({"action": "nope"})
    assert result.returncode != 0
    # Nothing was printed for the Runtime to read: no reply, so no action was accepted.
    assert not result.stdout.lstrip().startswith("{")
    assert protocol.reply_kind("nope", None, failed=True) == protocol.MALFORMED
    assert protocol.reply_kind("nope", "", failed=True) == protocol.MALFORMED


REFUSAL_CASES = [
    pytest.param("reconcile", "reconcile", agent._BusyRefusal("The unresolved update evidence could not be safely reconciled."),
                 protocol.REFUSED, id="reconcile-busy"),
    pytest.param("reconcile", "reconcile",
                 agent._UnsupportedServiceManager(agent.UNSUPPORTED_SERVICE_MANAGER_MESSAGE),
                 protocol.REFUSED, id="reconcile-unsupported-service-manager"),
    pytest.param("accept", "accept", agent._BusyRefusal("The unresolved update is still active."),
                 protocol.REFUSED, id="accept-busy"),
    pytest.param("accept", "accept",
                 agent._AcknowledgementUnknown("The accepted update acknowledgement is unknown."),
                 protocol.UNKNOWN, id="accept-acknowledgement-unknown"),
    pytest.param("launch", "launch_job", agent._BusyRefusal("The unresolved update is still active."),
                 protocol.REFUSED, id="launch-busy"),
    pytest.param("launch", "launch_job",
                 agent._AcknowledgementUnknown("The native launch acknowledgement is unknown."),
                 protocol.UNKNOWN, id="launch-acknowledgement-unknown"),
]


@pytest.mark.parametrize("action, helper, error, kind", REFUSAL_CASES)
def test_refusals_this_helper_prints_read_as_the_schema_documents(monkeypatch, capsys, tmp_path, action, helper, error, kind):
    monkeypatch.setattr(agent, helper, _raise(error))
    payload = {"action": action, "root": str(tmp_path)}
    if action == "launch":
        payload["operation_id"] = "a" * 32

    code, reply = _run_main(monkeypatch, capsys, payload)

    assert code == 1
    assert isinstance(reply, dict)
    assert reply["reason"] == error.reason
    assert protocol.validate_reply(action, reply, failed=True) == kind
    assert protocol.reply_kind(action, reply, failed=True) == kind
    if kind == protocol.UNKNOWN:
        # A withheld acknowledgement: the operation may have started, so the reply asks
        # the Runtime to observe and never to launch again.
        assert reply["disposition"] == "acknowledgement-unknown"
        assert reply["blocker"] == "held"
        assert reply["next_action"] == "observe"
    elif action in {"accept", "launch"}:
        # Accept and launch refuse with the route facts of the operation they declined.
        assert reply["disposition"] == "refused"
        assert reply["blocker"] == "held"


def _accepted_job(operation_id: str) -> dict:
    """An accepted job as this helper records it, through the helper's own projection."""
    job = {"format": agent.JOB_FORMAT, "operation_id": operation_id, "state": "active"}
    job["launch_status"] = "acknowledged"
    return job


def test_result_replies_this_helper_prints_read_as_the_schema_documents(monkeypatch, capsys, tmp_path):
    operation_id = "b" * 32
    job = _accepted_job(operation_id)
    job["route_disposition"] = agent._new_route_disposition()
    monkeypatch.setattr(agent, "accept", lambda _request: dict(job))
    monkeypatch.setattr(agent, "launch_job", lambda _root, _operation_id: dict(job))

    cases = [
        ("accept", {"action": "accept", "root": str(tmp_path)}),
        ("launch", {"action": "launch", "root": str(tmp_path), "operation_id": operation_id}),
    ]
    for action, payload in cases:
        code, reply = _run_main(monkeypatch, capsys, payload)
        assert code == 0
        assert protocol.validate_reply(action, reply) == protocol.RESULT
        assert protocol.reply_kind(action, reply) == protocol.RESULT
        assert reply["disposition"] == "accepted-new"
        assert reply["blocker"] == "held"
        assert reply["launch_status"] == "acknowledged"


def test_confirmed_and_withheld_route_outcomes_are_results_the_schema_accepts(monkeypatch, capsys, tmp_path):
    operation_id = "c" * 32
    confirmation = {"operation_id": operation_id, "outcome": "updated", "confirmed": True,
                    "transaction_id": "d" * 32, "journal_sha256": "e" * 64,
                    "selection_sha256": "f" * 64, "ready_instance_id": "0" * 32,
                    "ready_identity": {"release": 5, "managed_by": None},
                    "message": "Updated to release 5."}
    confirmed = _accepted_job(operation_id)
    confirmed["state"] = "updated"
    confirmed["route_disposition"] = agent._with_route_disposition(
        {}, "confirmed-prior", blocker="cleared", confirmation=confirmation)
    withheld = _accepted_job(operation_id)
    withheld["state"] = "recovery-needed"
    withheld["route_disposition"] = agent._with_route_disposition(
        {}, "acknowledgement-unknown", blocker="held")
    monkeypatch.setattr(agent, "accept", lambda _request: confirmed)

    code, reply = _run_main(monkeypatch, capsys, {"action": "accept", "root": str(tmp_path)})

    assert code == 0
    assert protocol.validate_reply("accept", reply) == protocol.RESULT
    assert (reply["confirmed"], reply["outcome"], reply["new_admission"], reply["next_action"]) == (
        True, "updated", False, "observe")

    monkeypatch.setattr(agent, "accept", lambda _request: withheld)

    code, reply = _run_main(monkeypatch, capsys, {"action": "accept", "root": str(tmp_path)})

    assert code == 0
    assert protocol.validate_reply("accept", reply) == protocol.RESULT
    assert reply["disposition"] == "acknowledgement-unknown"
    assert reply["next_action"] == "observe"
    assert "confirmed" not in reply

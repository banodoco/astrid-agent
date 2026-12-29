"""The generation command line is a thin client of the already-running host.

Plan 54 ``SP-17``. Starting the CLI and sending one ``generate`` request must
not import the heavy generation stack — the requirements/custody admission
stack, the packs and their third-party dependencies — and it must issue exactly
one dispatch to the running host: the command line is a client, not a second
executor. Everything is asserted in one fresh interpreter, so the import graph is
the one a real process start has.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# The running host's own work: admitting and recording a requirements plan is
# never the client's, not even when the client reads its own command surface.
_HOST_ONLY_PREFIXES = (
    "astrid.core.generation.requirements_admission",
    "astrid.core.generation.requirements_record",
    "astrid.core.generation.requirements_apply",
)

# Heavy stacks a client must not import to route and parse one request: the
# packs and their schema stack, and the distribution metadata SP-27 took off the
# command line.
_LAZY_PREFIXES = _HOST_ONLY_PREFIXES + (
    "astrid.packs",
    "vibecomfy",
    "jsonschema",
    "yaml",
    "filelock",
    "importlib.metadata",
)


def _request_script() -> str:
    """The CLI's own seams stand in for the SDK facade and the Runtime connection."""
    return (
        "import contextlib, json, sys\n"
        "from types import SimpleNamespace\n"
        "HOST_ONLY = " + repr(_HOST_ONLY_PREFIXES) + "\n"
        "LAZY = " + repr(_LAZY_PREFIXES) + "\n"
        "def present(prefixes):\n"
        "    return sorted(m for m in sys.modules if m.startswith(prefixes))\n"
        "from astrid.core.generation import cli\n"
        "from astrid.core.gateway import main\n"
        # The gateway takes this census on every `generate` invocation, so it is
        # part of what a process start imports before the request is sent.
        "census = cli.subcommand_names()\n"
        "at_start = present(LAZY)\n"
        "opens, sends = [], []\n"
        "def open_client():\n"
        "    opens.append(1)\n"
        "    return contextlib.nullcontext('runtime-client')\n"
        "def generate(**kwargs):\n"
        "    sends.append(kwargs)\n"
        "    return SimpleNamespace(ok=True, to_dict=lambda: {'task_id': 'task-1'})\n"
        "cli._open_client = open_client\n"
        "cli._generate_facade = lambda: SimpleNamespace(\n"
        "    image=generate, _typed_command=lambda *a, **k: generate)\n"
        "rc = main(['generate', 'image', 'a dog', '--project', 'demo', '--no-wait', '--json'])\n"
        "print()\n"
        "print('result=' + json.dumps({\n"
        "    'rc': rc, 'opens': len(opens), 'sends': len(sends),\n"
        "    'client': sends[0].get('client') if sends else None,\n"
        "    'census_has_requirements': 'requirements' in census,\n"
        "    'at_start': at_start, 'host_only_after_request': present(HOST_ONLY)}))\n"
    )


def _result_of(script: str) -> dict[str, object]:
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    line = next(line for line in result.stdout.splitlines() if line.startswith("result="))
    return json.loads(line.removeprefix("result="))


def test_one_request_reaches_the_running_host_without_the_heavy_stack() -> None:
    seen = _result_of(_request_script())

    # Importing the client and reading its own command surface loads nothing heavy.
    assert seen["census_has_requirements"] is True, "the census still covers the whole surface"
    assert seen["at_start"] == []

    # Exactly one host dispatch: one Runtime connection, one request sent with it,
    # and the requirements/custody admission stack stayed on the host.
    assert seen["rc"] == 0
    assert seen["opens"] == 1
    assert seen["sends"] == 1
    assert seen["client"] == "runtime-client"
    assert seen["host_only_after_request"] == []

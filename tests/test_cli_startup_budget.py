"""Start-up budget proof for the launcher help path (Plan 54 ``SP-27``).

``astrid --help`` is the top-level command contract, so it must stay cheap: it
must not run a full pack discovery (about 1.7 s: a 0.3 s import plus a 1.4 s
scan) just to print usage. This test runs the real launcher under
``python -X importtime`` and asserts the named heavy modules stay out of the
import trace, and — on CI — that the import work stays inside the card's plain
``--help`` budget. The ``generate --help`` half of the card is asserted below:
its path must stay off pack discovery, ``filelock``, the placement/execution
stack, the SDK facade and ``importlib.metadata``.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Heavy stacks the plain launcher help must not pull in (Plan 54 SP-27).
_FORBIDDEN_ON_HELP = ("astrid.core.pack", "jsonschema", "yaml")

_PLAIN_HELP = "import astrid.omp_agent as m; raise SystemExit(m.main(['--help']))"

# Card budget: plain `--help` under 300 ms on CI (import work, not interpreter start).
_PLAIN_HELP_SELF_US = 300_000


def _importtrace(script: str) -> tuple[list[str], int, str]:
    """Run ``script`` under ``python -X importtime``; return modules, self-us and stdout."""
    result = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 0, result.stderr
    modules: list[str] = []
    self_us = 0
    for line in result.stderr.splitlines():
        if not line.startswith("import time:") or line.startswith("import time: self"):
            continue
        head, sep, name = line.rpartition("|")
        if not sep:
            continue
        modules.append(name.strip())
        try:
            self_us += int(head.split(":")[1].split("|")[0])
        except (IndexError, ValueError):
            pass
    return modules, self_us, result.stdout


def test_launcher_help_skips_pack_discovery() -> None:
    modules, self_us, stdout = _importtrace(_PLAIN_HELP)

    offenders = sorted({name for name in modules for bad in _FORBIDDEN_ON_HELP if name.startswith(bad)})
    assert offenders == [], f"launcher help imported heavy modules: {offenders}"

    # The help contract itself still renders (families, examples).
    assert "interactive Astrid agent" in stdout
    assert "Toolkit families:" in stdout
    for family in ("projects", "timelines", "media", "tasks", "runs", "doctor", "backup", "skills"):
        assert family in stdout, family

    if os.environ.get("CI"):
        assert self_us < _PLAIN_HELP_SELF_US, (
            f"plain --help import work {self_us / 1000:.0f} ms over {_PLAIN_HELP_SELF_US / 1000:.0f} ms"
        )


# Heavy stacks the plain ``generate`` help must not pull in (Plan 54 SP-27).
_FORBIDDEN_ON_GENERATE_HELP = (
    "astrid.core.pack",
    "jsonschema",
    "yaml",
    "filelock",
    "astrid.core.execution",
    "astrid.core.generation.preflight",
    "astrid.core.generation.placement",
    "astrid.core.generation.comfy_portable",
    "astrid.sdk.generation",
    "importlib.metadata",
    "urllib.request",
)

_GENERATE_HELP = (
    "from astrid.core.gateway import main; raise SystemExit(main(['generate', '--help']))"
)

# Card budget: ``generate --help`` under 150 ms of import work (Plan 54 SP-27).
# ``SP-27b`` held about 165-175 ms and left the eager ``astrid.core.contracts``
# package import in the trace; ``SP-27c`` made that package's re-exports lazy,
# which dropped the ``schema``/``artifact_types``/``identifiers`` stack and
# brought the measured value on the Release 19 host to about 105-110 ms.
_GENERATE_HELP_SELF_US = 150_000


def test_generate_help_skips_the_generation_stack() -> None:
    modules, self_us, stdout = _importtrace(_GENERATE_HELP)

    offenders = sorted({name for name in modules for bad in _FORBIDDEN_ON_GENERATE_HELP if name.startswith(bad)})
    assert offenders == [], f"generate help imported heavy modules: {offenders}"

    # The command contract itself still renders, with every subcommand.
    assert "usage: astrid generate" in stdout
    for subcommand in ("list", "image", "video", "audio", "workflow", "targets", "install-comfyui"):
        assert subcommand in stdout, subcommand

    if os.environ.get("CI"):
        assert self_us < _GENERATE_HELP_SELF_US, (
            f"generate --help import work {self_us / 1000:.0f} ms over {_GENERATE_HELP_SELF_US / 1000:.0f} ms"
        )


# Eager ``astrid.core.contracts`` submodules SP-27c took off the help path. The
# help path still needs ``astrid.core.contracts.errors`` (the gateway error
# boundary imports it directly), which is why only the package's other
# re-exports are forbidden here.
_FORBIDDEN_ON_GENERATE_HELP_LAZY_CONTRACTS = (
    "astrid.core.contracts.schema",
    "astrid.core.contracts.artifact_types",
    "astrid.core.contracts.identifiers",
    "astrid.core.contracts.scoped_config",
    "astrid.core.contracts.writer",
    "astrid.core.contracts.project_theme",
    "astrid.core.contracts.managed_generation_result",
)


def test_generate_help_skips_the_eager_contracts_package() -> None:
    """SP-27c: the contracts package is imported, its submodules are not."""
    modules, _self_us, _stdout = _importtrace(_GENERATE_HELP)

    offenders = sorted(
        {
            name
            for name in modules
            for bad in _FORBIDDEN_ON_GENERATE_HELP_LAZY_CONTRACTS
            if name.startswith(bad)
        }
    )
    assert offenders == [], f"generate help imported eager contracts submodules: {offenders}"


def test_contracts_reexports_are_lazy_and_complete() -> None:
    """SP-27c: every ``from astrid.core.contracts import X`` still resolves."""
    script = (
        "import sys\n"
        "import astrid.core.contracts as c\n"
        "eager = sorted(m for m in sys.modules if m.startswith('astrid.core.contracts.'))\n"
        "missing = [n for n in c.__all__ if getattr(c, n, None) is None]\n"
        "print('eager=' + ','.join(eager))\n"
        "print('missing=' + ','.join(missing))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 0, result.stderr
    fields = dict(line.split("=", 1) for line in result.stdout.split())
    assert fields["eager"] == "", f"bare contracts import pulled in {fields['eager']}"
    assert fields["missing"] == "", f"unresolved contracts re-exports: {fields['missing']}"


def test_generate_install_comfyui_keeps_its_default_destination(tmp_path, monkeypatch) -> None:
    """The lazy ``--destination`` default still resolves to the portable install root."""
    from astrid.core.generation import cli, comfy_portable

    seen: dict[str, object] = {}

    def fake_main(parsed, **_kwargs):
        seen["destination"] = parsed.destination
        return 0

    monkeypatch.setattr(comfy_portable, "main", fake_main)
    monkeypatch.setenv("HOME", str(tmp_path))

    parser = cli._parser(include_requirements=False)
    parsed = parser.parse_args(["install-comfyui"])
    assert parsed.destination is None, "the parser must not resolve the default while it renders help"

    assert cli._main_request(["install-comfyui"], None) == 0
    assert seen["destination"] == comfy_portable.default_destination(os.environ, sys.platform)

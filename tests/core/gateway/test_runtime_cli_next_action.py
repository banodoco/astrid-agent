import json

import pytest

from astrid import runtime_cli


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("workspace_identity_mismatch", "check that the selected workspace matches the requested workspace"),
        ("workspace_ambiguous", "select one workspace with astrid projects select <project>"),
        ("observation_timeout", "retry the command; if it continues, inspect astrid doctor"),
        ("runtime_unavailable", "run the Astrid install line again"),
    ],
)
def test_runtime_cli_errors_suggest_a_cause_specific_action(monkeypatch, capsys, code, expected):
    monkeypatch.setattr(runtime_cli, "resolve_runtime_data_root", lambda: "/tmp/astrid-data")
    monkeypatch.setattr(runtime_cli, "ensure_no_unmigrated_runtime", lambda _root: None)

    class Unavailable:
        def __init__(self):
            raise runtime_cli.RuntimeCLIError("failure", code=code)

    monkeypatch.setattr(runtime_cli, "RuntimeCLI", Unavailable)
    assert runtime_cli.main(["status", "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["next_action"] == expected


def test_core_skill_uses_launcher_without_checkout_python_hint():
    from pathlib import Path

    skill = Path("astrid/packs/_core/docs/SKILL.md").read_text()
    assert "Commands run through the launcher" in skill
    assert "Python shown at the top" not in skill

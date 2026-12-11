"""WS-17 draft: keep the existing preview and human refusal boundary intact.

These exercise the existing P56 alignment path, not the pending requirements
renderer. Joined WS-9/WS-3 copy and behavior are separate acceptance checks.
"""
from __future__ import annotations

import json
import sys

import pytest

from astrid.core.generation import asset_alignment as alignment, cli, entries, node_approvals


NODE = {
    "repo": "https://example.test/consent-pack.git",
    "commit": "a" * 40,
    "requirements_txt": "deps/requirements.txt",
    "pip_no_deps": ["first==1", "last==2"],
}


def _manifest():
    return {
        "id": "mine",
        "provider_only": False,
        "modes": [{
            "mode": "workflow",
            "workflow": None,
            "models": [],
            "unlocked": [],
            "node_packs": [{
                "name": "consent-pack",
                "repository": NODE["repo"],
                "revision": NODE["commit"],
                "requirements_txt": NODE["requirements_txt"],
                "pip_no_deps": NODE["pip_no_deps"],
                "requires_code_consent": True,
            }],
        }],
    }


def _no_effect(*args, **kwargs):
    pytest.fail("preview/refusal reached an effect")


def test_preview_reports_unreviewed_without_selecting_or_writing(tmp_path, monkeypatch):
    root = tmp_path / "engine"
    target = alignment.ManagedAssetTarget(
        root, root / "models", root / "nodes", sys.executable,
        "http://127.0.0.1:8188", "a" * 64, root / "cache.json",
    )
    monkeypatch.setattr(entries, "find_entry", _no_effect)
    monkeypatch.setattr(alignment, "selected_target", _no_effect)
    monkeypatch.setattr(node_approvals, "write_entry_approvals", _no_effect)
    monkeypatch.setattr("subprocess.run", _no_effect)
    report = alignment.align(entry_id="mine", target=target, manifests=[_manifest()])
    assert report["status"] == "not_ready"
    assert report["applied"] is False
    assert "consent-pack" in report["next_action"]
    assert NODE["commit"] in report["next_action"]
    assert "no matching shipped pin or local code approval" in report["next_action"]
    assert not root.exists()


def test_json_refusal_keeps_human_warning_and_no_effect(monkeypatch, capsys):
    monkeypatch.setattr(alignment, "catalog_manifests", lambda *args: [_manifest()])
    monkeypatch.setattr(entries, "find_entry", lambda *args: None)
    monkeypatch.setattr(alignment, "selected_target", _no_effect)
    monkeypatch.setattr(node_approvals, "write_entry_approvals", _no_effect)
    monkeypatch.setattr("subprocess.run", _no_effect)
    assert cli.main(["align", "--entry", "mine", "--apply", "--consent", "user_env", "--json"]) == 2
    refusal = json.loads(capsys.readouterr().out)
    assert refusal["status"] == "blocked"
    issue = refusal["issues"][0]
    assert issue["code"] == "needs_consent"
    fix = refusal["fixes"][0]
    assert fix["id"] in issue["fix_ids"]
    assert fix["who"] == "human"
    assert "argv" not in fix
    warning = fix["instruction"]["step"]
    for fact in (
        NODE["repo"], NODE["commit"], NODE["requirements_txt"], *NODE["pip_no_deps"],
        "files", "credentials", "network", "install time", "install.py is never run",
    ):
        assert fact in warning
    then = fix["instruction"]["then_argv"]
    token = node_approvals.consent_token(
        node_approvals.approval_record(NODE, placement_class="local"),
    )
    assert then[-2:] == ["--consent", "code=" + token]
    assert "--dry-run" not in then
    # The instruction is evidence only. Never invoke the offered follow-up.

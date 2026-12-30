"""Read-only deployment profile diagnostics work even without the optional SDK."""

import json

import pytest

from astrid.packs.cloud_tools import cli, deployment_registry, reference_pricing
from astrid.sdk import storage_root


@pytest.mark.parametrize(("contents", "reason"), [
    (None, "no deployment profile"),
    (b'{"schema":"unfinished', "not JSON"),
    (b'{"extra":"private-fixture"}', "schema"),
    (b'\xff', "UTF-8"),
])
def test_bad_active_profile_is_data_before_client_lookup(tmp_path, monkeypatch, capsys, contents, reason):
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    monkeypatch.setenv(deployment_registry.PROFILE_ENV, "ghost")
    path = tmp_path / "deployments" / "ghost.json"
    if contents is not None:
        path.parent.mkdir()
        path.write_bytes(contents)
    monkeypatch.setattr(cli, "_modal", lambda: pytest.fail("must not open an SDK client"))
    monkeypatch.setattr(cli, "_credentials", lambda: pytest.fail("must not read credentials"))

    code = cli.main(["status", "--json"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code == cli.EXIT_FAILED and not captured.err
    assert payload["ok"] is False and payload["command"] == "status"
    assert payload["error"]["code"] == "invalid_profile"
    assert payload["pin"] == cli.pin_report()
    assert payload["pin"]["profile"] == "ghost" and payload["pin"]["pinned"] is False
    assert reason in payload["pin"]["reason"]
    assert payload["pin"]["reason"] == payload["error"]["message"]
    assert payload["pricing"] == payload["pin"]["reference"] == reference_pricing.unpriced_summary()
    assert "private-fixture" not in captured.out
    if contents is None:
        assert not path.parent.exists()
    else:
        assert path.read_bytes() == contents


def test_bad_explicit_profile_has_a_human_refusal(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    monkeypatch.delenv(deployment_registry.PROFILE_ENV, raising=False)
    monkeypatch.setattr(cli, "_modal", lambda: pytest.fail("unexpected SDK lookup"))

    assert cli.main(["status", "--profile", "ghost"]) == cli.EXIT_FAILED
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "invalid_profile" in captured.err and "ghost" in captured.err


def test_unselected_profile_preserves_credential_refusal(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(tmp_path))
    monkeypatch.delenv(deployment_registry.PROFILE_ENV, raising=False)
    monkeypatch.setattr(cli, "_modal", object)

    def missing():
        raise cli.CliRefusal("synthetic refusal", code="credentials_missing")

    monkeypatch.setattr(cli, "_credentials", missing)
    assert cli.main(["status", "--json"]) == cli.EXIT_FAILED
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "credentials_missing"
    assert payload["pin"]["profile"] is None and payload["pin"]["pinned"] is False
    assert payload["pricing"] == payload["pin"]["reference"]

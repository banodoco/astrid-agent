"""Only the explicit isolated product-host entry point may carry an in-memory picker."""

import pytest

from astrid.installer import foreground, service
from astrid.installer.core import Version, switch, write_json


def installed(tmp_path):
    root = tmp_path / "program"
    target = root / "versions" / "test"
    target.mkdir(parents=True)
    data = tmp_path / "data"
    version = Version(target, target / "py" / "bin" / "python", target / "profile.json", {}, 0, "pinokio")
    write_json(target / "version.json", version.document())
    write_json(root / "install.json", {"owner": service.LABEL, "managed_by": "pinokio", "data_root": str(data)})
    switch(root, version)
    return root, version, data


def test_no_ambient_editor_or_cli_grant(tmp_path, monkeypatch):
    _, version, data = installed(tmp_path)
    monkeypatch.setenv("ASTRID_LOCAL_EDITOR", "true")
    ordinary = service.command(version, data, extra_args=["--hosted-origin", "off"])[-1]
    assert "_local_editor" not in ordinary and "selected_editor" not in ordinary
    opt_in = service.command(version, data, extra_args=["--hosted-origin", "off"], _with_local_editor=True)[-1]
    assert opt_in.split("sys.exit(main(")[0] == ordinary.split("sys.exit(main(")[0]
    assert opt_in.endswith("sys.exit(main(_args, managed_launch=_context, selected_editor=_local_editor))")


@pytest.mark.parametrize("kwargs", [
    {"windows": True}, {"custody_fd": 42}, {"_legacy_runtime_tail": True},
    {"extra_args": []}, {"extra_args": ["--hosted-origin", "https://example.test"]},
    {"extra_args": ["--hosted-origin", "off", "--profile", "astrid"]},
])
def test_nonlocal_and_special_actions_cannot_request_local_approval(tmp_path, kwargs):
    _, version, data = installed(tmp_path)
    options = {"extra_args": ["--hosted-origin", "off"], **kwargs}
    with pytest.raises(ValueError, match="unavailable"):
        service.command(version, data, _with_local_editor=True, **options)


def test_wrong_interpreter_and_custody_refused_before_picker(tmp_path, monkeypatch):
    root, _, _ = installed(tmp_path)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "local"))
    monkeypatch.delenv("ASTRID_INSTALL_CUSTODY", raising=False)
    monkeypatch.setattr(foreground, "command", lambda *a, **k: pytest.fail("unexpected launch"))
    with pytest.raises(ValueError, match="isolated"):
        foreground.launch(root, ["--hosted-origin", "off"], local_editor=object())
    monkeypatch.setenv("ASTRID_INSTALL_CUSTODY", "untrusted")
    with pytest.raises(ValueError, match="normal local-only"):
        foreground.launch(root, ["--hosted-origin", "off"], local_editor=object())

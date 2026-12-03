"""Exercise the public Linux custody launch when delegation is unavailable."""

import sys

import pytest

from astrid.core.execution.process_group import CleanupUncertainError, popen_owned_process


def test_owned_launch_refuses_before_exec_without_delegation(tmp_path, monkeypatch):
    missing = tmp_path / "unavailable-delegation"
    monkeypatch.setenv("ASTRID_CGROUP_ROOT", str(missing))
    marker = tmp_path / "workload-started"
    command = [
        sys.executable, "-I", "-c",
        "from pathlib import Path; import sys; Path(sys.argv[1]).touch()", str(marker),
    ]
    if not sys.platform.startswith("linux"):
        # Other platforms use their native custody provider.
        assert popen_owned_process(command).wait(timeout=5) == 0
        assert marker.is_file()
        return
    with pytest.raises(CleanupUncertainError, match="delegated cgroup"):
        popen_owned_process(command).wait(timeout=5)
    assert not marker.exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux systemd user scope")
def test_owned_launch_refuses_user_scope_before_exec(tmp_path, monkeypatch):
    import os

    scope = tmp_path / f"user@{os.getuid()}.service" / "app.scope"
    scope.mkdir(parents=True)
    monkeypatch.setenv("ASTRID_CGROUP_ROOT", str(scope))
    marker = tmp_path / "executed"
    with pytest.raises(CleanupUncertainError, match="systemd user scope.*astrid-custody-setup"):
        popen_owned_process(["/usr/bin/touch", str(marker)]).wait(timeout=5)
    assert not marker.exists()

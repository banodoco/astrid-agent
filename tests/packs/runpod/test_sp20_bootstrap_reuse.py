"""SP-20: a first job reuses the environment a previously used volume already carries.

The reuse decision is made on the controller from the pinned volume through the claim's
own operations, keyed on the recipe and lock digests: no live pod, no network. A volume
that carries the record has its virtual environment restored and its bootstrap run
unchanged, so the job does not install the environment the volume already holds.
"""

from __future__ import annotations

import shlex
from pathlib import Path
from types import SimpleNamespace

from astrid.core.generation import engine_recipe
from astrid.packs.runpod import remote_placement as rp
from astrid.packs.runpod.remote_placement import (
    Claim,
    Limits,
    RemotePlacement,
    bootstrap_reuse_key,
)
from tests.packs.runpod.test_remote_placement import FakePod, _provider
from tests.packs.runpod.test_remote_placement import sources as sources  # noqa: F401

VOLUME = {"mount_path": "/workspace", "size_gb": 200}


def _key(root: Path) -> str:
    return bootstrap_reuse_key(rp.ENGINE_ID, rp.RunPodInstallation.platform, root)


def _record(root: Path) -> str:
    return f"/workspace/{rp.BOOTSTRAP_VOLUME_DIRNAME}/{_key(root)}"


def _restore_command(root: Path) -> str:
    record = _record(root)
    return f"test -f {shlex.quote(record + '/ok')} && tar -xzf {shlex.quote(record + '/env.tar')} -C /"


class RecordPod(FakePod):
    """FakePod plus the one command that checks the volume's record and restores it."""

    def exec(self, command, timeout=600):
        if command.startswith("test -f ") and "&& tar -xzf " in command:
            self.exec_log.append(command)
            path = command.split(" ", 2)[2].split(" && ", 1)[0].strip("'")
            return (0 if path in self.files else 1), "", "" if path in self.files else "no record"
        return super().exec(command, timeout)


class UnreadableArchivePod(RecordPod):
    """A volume whose record's marker is there and whose archive cannot be read."""

    def exec(self, command, timeout=600):
        if command.startswith("test -f ") and "&& tar -xzf " in command:
            self.exec_log.append(command)
            return 1, "", "cannot read the volume archive"
        return FakePod.exec(self, command, timeout)


def _prepare(tmp_path, sources, *, volume=VOLUME, files=None, pod_class=RecordPod):
    provider = _provider(sources, volume=dict(files or {}))
    provider.existing.add("pod-1")
    pod = pod_class(provider.volume, provider.marker)
    placement = RemotePlacement(provider, limits=Limits(poll_seconds=0), source_root=sources,
                                clock=lambda: 1000.0, sleep=lambda _seconds: None)
    state = placement.prepare_claimed(Claim("pod-1", pod, {}), out=tmp_path / "out",
                                      deadline_seconds=3600, volume=volume)
    return placement, state, pod


def _notes(state, step):
    return [entry for entry in state.steps if entry["step"] == step]


def test_a_volume_carrying_the_recipe_and_lock_digest_reuses_its_environment(tmp_path, sources):
    record = _record(sources)
    _placement, state, pod = _prepare(tmp_path, sources,
                                      files={f"{record}/ok": b"ok", f"{record}/env.tar": b"env"})
    # One operation decides it: the record's own marker and its archive, read together.
    assert [command for command in pod.exec_log if "env.tar" in command] == [_restore_command(sources)]
    note = _notes(state, "bootstrap")[0]
    assert (note["status"], note["key"], note["digest"]) == (
        "reused", _key(sources), rp.source_digest(sources))
    # The run that built the environment publishes it, under the same recipe and lock digests.
    job = next(command for command in pod.job_log if "pod_bootstrap.sh" in command)
    assert f"export ASTRID_BOOTSTRAP_VOLUME_ROOT={shlex.quote('/workspace/' + rp.BOOTSTRAP_VOLUME_DIRNAME)} " \
           f"ASTRID_BOOTSTRAP_KEY={shlex.quote(_key(sources))}; " in job


def test_a_volume_without_the_record_installs_and_publishes_one(tmp_path, sources):
    _placement, state, pod = _prepare(tmp_path, sources, files={})
    # The record is consulted in one operation; it misses, so today's install runs.
    assert [command for command in pod.exec_log if "env.tar" in command] == [_restore_command(sources)]
    assert _notes(state, "bootstrap")[0]["status"] == "done"
    job = next(command for command in pod.job_log if "pod_bootstrap.sh" in command)
    assert "ASTRID_BOOTSTRAP_VOLUME_ROOT=/workspace/astrid/bootstrap" in job
    assert f"ASTRID_BOOTSTRAP_KEY={_key(sources)}" in job


def test_a_changed_recipe_or_lock_never_matches_the_record(tmp_path, sources):
    files = {f"{_record(sources)}/ok": b"ok", f"{_record(sources)}/env.tar": b"env"}
    (sources / "src/astrid-agent/runtime.lock.json").write_text('{"source_commit": "2"}', encoding="utf-8")
    assert _record(sources) not in files
    _placement, state, pod = _prepare(tmp_path, sources, files=files)
    assert [command for command in pod.exec_log if "env.tar" in command] == [_restore_command(sources)]
    assert _notes(state, "bootstrap")[0]["status"] == "done"


def test_no_pinned_volume_never_consults_or_publishes_a_record(tmp_path, sources):
    _placement, state, pod = _prepare(tmp_path, sources, volume=None, files={})
    assert not any("env.tar" in command for command in pod.exec_log)
    assert "ASTRID_BOOTSTRAP_VOLUME_ROOT" not in " ".join(pod.job_log)
    assert _notes(state, "bootstrap")[0]["status"] == "done"


def test_an_unreadable_record_falls_through_to_the_unchanged_install(tmp_path, sources):
    record = _record(sources)
    _placement, state, pod = _prepare(
        tmp_path, sources, files={f"{record}/ok": b"ok", f"{record}/env.tar": b"env"},
        pod_class=UnreadableArchivePod)
    assert _notes(state, "bootstrap")[0]["status"] == "done"
    assert any("bash pod_bootstrap.sh" in command for command in pod.job_log)
    assert any("engines install" in command for command in pod.job_log)


def test_the_record_is_keyed_on_the_recipe_and_lock_digests(tmp_path, sources, monkeypatch):
    base = bootstrap_reuse_key(rp.ENGINE_ID, rp.RunPodInstallation.platform, sources)
    assert base == bootstrap_reuse_key(rp.ENGINE_ID, rp.RunPodInstallation.platform, sources)

    recipe = SimpleNamespace(environments=[
        SimpleNamespace(name="primary",
                        requirements=SimpleNamespace(packaged_lock=SimpleNamespace(sha256="a" * 64))),
    ])
    monkeypatch.setattr(engine_recipe, "load_recipe", lambda engine, platform: recipe)
    monkeypatch.setattr(engine_recipe, "recipe_digest", lambda loaded: "b" * 64)
    with_lock = bootstrap_reuse_key(rp.ENGINE_ID, rp.RunPodInstallation.platform, sources)
    assert with_lock != base

    # The runtime lock alone moves the key, and so does the recipe digest alone.
    (sources / "src/astrid-agent/runtime.lock.json").write_text('{"source_commit": "2"}', encoding="utf-8")
    assert bootstrap_reuse_key(rp.ENGINE_ID, rp.RunPodInstallation.platform, sources) != with_lock
    monkeypatch.setattr(engine_recipe, "recipe_digest", lambda loaded: "c" * 64)
    assert bootstrap_reuse_key(rp.ENGINE_ID, rp.RunPodInstallation.platform, sources) != with_lock

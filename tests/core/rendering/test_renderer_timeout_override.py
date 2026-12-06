"""ASTRID_RENDERER_TIMEOUT_SECONDS raises a renderer's fixed time allowance."""
import pytest

from astrid.core.rendering.service import RENDERER_TIMEOUT_ENV, _renderer_timeout
from astrid.core.subprocess_env import build_child_subprocess_env


def test_manifest_allowance_is_kept_without_an_override(monkeypatch):
    monkeypatch.delenv(RENDERER_TIMEOUT_ENV, raising=False)
    assert _renderer_timeout(600) == 600
    assert _renderer_timeout(None) is None


def test_override_raises_but_never_lowers_or_invents_an_allowance(monkeypatch):
    monkeypatch.setenv(RENDERER_TIMEOUT_ENV, "5400")
    assert _renderer_timeout(600) == 5400
    assert _renderer_timeout(None) is None
    monkeypatch.setenv(RENDERER_TIMEOUT_ENV, "60")
    assert _renderer_timeout(600) == 600
    monkeypatch.setenv(RENDERER_TIMEOUT_ENV, "0")
    assert _renderer_timeout(600) == 600


def test_override_must_be_a_number(monkeypatch):
    monkeypatch.setenv(RENDERER_TIMEOUT_ENV, "an hour")
    with pytest.raises(ValueError, match=RENDERER_TIMEOUT_ENV):
        _renderer_timeout(600)


def test_override_reaches_the_render_host():
    env = build_child_subprocess_env(base={}, parent={RENDERER_TIMEOUT_ENV: "5400"})
    assert env.get(RENDERER_TIMEOUT_ENV) == "5400"

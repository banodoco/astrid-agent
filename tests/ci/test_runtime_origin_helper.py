"""Unit tests for ``tests.helpers.runtime.assert_runtime_origin`` (SW-1a).

The helper accepts a module that lives in the Runtime checkout, or an installed
``astrid-runtime`` whose PEP 610 ``direct_url.json`` names the expected commit and
whose bytes match the checkout. These tests build both worlds from temporary
directories; no real Runtime is needed.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sys

import pytest

from tests.helpers.runtime import assert_runtime_origin

COMMIT = "a" * 40
OTHER_COMMIT = "b" * 40
MODULE = Path("runtime_protocol") / "timeline_commit_store.py"
MODULE_BYTES = b'"""The Runtime commit store."""\n'


def _checkout(tmp_path: Path) -> Path:
    """A checkout holding the module at its Runtime-relative path."""
    checkout = tmp_path / "astrid-runtime"
    module = checkout / MODULE
    module.parent.mkdir(parents=True)
    module.write_bytes(MODULE_BYTES)
    return checkout


@contextmanager
def _site_packages(tmp_path: Path, direct_url: dict | None):
    """A fake site-packages carrying ``astrid_runtime-0.1.0.dist-info``."""
    site = tmp_path / "site-packages"
    dist_info = site / "astrid_runtime-0.1.0.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: astrid-runtime\nVersion: 0.1.0\n", encoding="utf-8",
    )
    if direct_url is not None:
        (dist_info / "direct_url.json").write_text(json.dumps(direct_url), encoding="utf-8")
    sys.path.insert(0, str(site))
    try:
        yield site
    finally:
        sys.path.remove(str(site))


def _install(site: Path, *, content: bytes = MODULE_BYTES) -> Path:
    """Put the module into the fake distribution."""
    module = site / MODULE
    module.parent.mkdir(parents=True)
    module.write_bytes(content)
    return module


def _egg_info(checkout: Path) -> Path:
    """A source egg-info in the checkout, without a direct_url.json."""
    egg_info = checkout / "astrid_runtime.egg-info"
    egg_info.mkdir(parents=True)
    (egg_info / "PKG-INFO").write_text(
        "Metadata-Version: 2.4\nName: astrid-runtime\nVersion: 0.1.0\n", encoding="utf-8",
    )
    return egg_info


def test_accepts_module_inside_checkout(tmp_path):
    checkout = _checkout(tmp_path)
    assert_runtime_origin(checkout / MODULE, checkout, COMMIT)


def test_accepts_installed_archive_commit_and_identical_bytes(tmp_path):
    checkout = _checkout(tmp_path)
    direct_url = {"url": f"file:///wheels/archive/{COMMIT}.tar.gz"}
    with _site_packages(tmp_path, direct_url) as site:
        module = _install(site)
        assert_runtime_origin(module, checkout, COMMIT)


def test_accepts_installed_vcs_commit_id(tmp_path):
    checkout = _checkout(tmp_path)
    direct_url = {
        "url": "file:///src/astrid-runtime",
        "vcs_info": {"vcs": "git", "commit_id": COMMIT, "requested_revision": "HEAD"},
    }
    with _site_packages(tmp_path, direct_url) as site:
        module = _install(site)
        assert_runtime_origin(module, checkout, COMMIT)


def test_accepts_installed_checkout_file_uri(tmp_path):
    checkout = _checkout(tmp_path)
    direct_url = {"dir_info": {}, "url": checkout.as_uri()}
    with _site_packages(tmp_path, direct_url) as site:
        module = _install(site)
        assert_runtime_origin(module, checkout, COMMIT)


def test_refuses_file_uri_to_other_path(tmp_path):
    checkout = _checkout(tmp_path)
    direct_url = {"dir_info": {}, "url": (tmp_path / "elsewhere" / "astrid-runtime").as_uri()}
    with _site_packages(tmp_path, direct_url) as site:
        module = _install(site)
        with pytest.raises(AssertionError) as excinfo:
            assert_runtime_origin(module, checkout, COMMIT)
    message = str(excinfo.value)
    assert "nor points at the checkout" in message
    assert str(module) in message and str(checkout) in message and COMMIT in message


def test_accepts_real_dist_info_behind_egg_info_shadow(tmp_path):
    checkout = _checkout(tmp_path)
    _egg_info(checkout)
    direct_url = {"dir_info": {}, "url": checkout.as_uri()}
    with _site_packages(tmp_path, direct_url) as site:
        module = _install(site)
        sys.path.insert(0, str(checkout))
        try:
            assert_runtime_origin(module, checkout, COMMIT)
        finally:
            sys.path.remove(str(checkout))


def test_refuses_commit_mismatch(tmp_path):
    checkout = _checkout(tmp_path)
    direct_url = {"url": f"file:///wheels/archive/{OTHER_COMMIT}.tar.gz"}
    with _site_packages(tmp_path, direct_url) as site:
        module = _install(site)
        with pytest.raises(AssertionError) as excinfo:
            assert_runtime_origin(module, checkout, COMMIT)
    message = str(excinfo.value)
    assert OTHER_COMMIT in message
    assert str(module) in message and str(checkout) in message and COMMIT in message


def test_refuses_differing_bytes(tmp_path):
    checkout = _checkout(tmp_path)
    direct_url = {"url": f"file:///wheels/archive/{COMMIT}.tar.gz"}
    with _site_packages(tmp_path, direct_url) as site:
        module = _install(site, content=b"tampered\n")
        with pytest.raises(AssertionError, match="differs from the checkout"):
            assert_runtime_origin(module, checkout, COMMIT)


def test_refuses_when_distribution_absent(tmp_path, monkeypatch):
    checkout = _checkout(tmp_path)
    module = tmp_path / "elsewhere" / MODULE
    module.parent.mkdir(parents=True)
    module.write_bytes(MODULE_BYTES)
    monkeypatch.setattr(sys, "path", [str(tmp_path / "no-distributions")])
    with pytest.raises(AssertionError) as excinfo:
        assert_runtime_origin(module, checkout, COMMIT)
    message = str(excinfo.value)
    assert "no astrid-runtime distribution" in message
    assert str(module) in message and str(checkout) in message and COMMIT in message


def test_refuses_other_file_inside_checkout(tmp_path):
    checkout = _checkout(tmp_path)
    other = checkout / "wrong-source.py"
    other.write_bytes(MODULE_BYTES)
    with pytest.raises(AssertionError):
        assert_runtime_origin(other, checkout, COMMIT)


def test_refuses_checkout_uri_with_other_vcs_commit(tmp_path):
    checkout = _checkout(tmp_path)
    direct_url = {"url": checkout.as_uri(), "vcs_info": {"vcs": "git", "commit_id": "b" * 40}}
    with _site_packages(tmp_path, direct_url) as site:
        module = _install(site)
        with pytest.raises(AssertionError, match="names commit"):
            assert_runtime_origin(module, checkout, COMMIT)


def test_refuses_commit_only_in_a_parent_directory_of_the_url(tmp_path):
    checkout = _checkout(tmp_path)
    direct_url = {"url": f"file:///cache/{COMMIT}/other.tar.gz"}
    with _site_packages(tmp_path, direct_url) as site:
        module = _install(site)
        with pytest.raises(AssertionError):
            assert_runtime_origin(module, checkout, COMMIT)

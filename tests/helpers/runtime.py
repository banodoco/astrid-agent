"""The one way a test reaches a real Runtime (testing plan AT-1).

* ``runtime_checkout()`` is the only locator. It returns the Runtime source tree, found through
  ``ASTRID_RUNTIME_CHECKOUT`` or else the ``astrid-runtime`` sibling of this checkout (or of the
  main checkout, when this is a linked worktree). A missing Runtime fails in a lane that runs the
  ``integration`` tests and skips the module elsewhere (R-6). ``locate_runtime()`` is the same search without
  that verdict, for code that must still import when no Runtime is present.
* ``commit=`` runs the Runtime as of one commit (``git archive`` of the located tree, extracted once per
  process) instead of the working tree. ``vendored_runtime_commit()`` is the commit the vendored workspace
  client was produced from, so the schema digests agree.
* ``use_runtime()`` puts that tree on ``sys.path`` so ``runtime_protocol`` can be imported.
* The ``real_runtime`` fixture (``tests/conftest.py``) starts a daemon on a temp realm through
  ``new_runtime_daemon`` and stops it at teardown. Do not construct ``RuntimeDaemon`` in a test.

One process imports one Runtime tree: the first ``use_runtime`` wins, so every test of a run shares it.
"""

from __future__ import annotations

import atexit
import importlib.metadata
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from tests.lanes import unavailable

ENV = "ASTRID_RUNTIME_CHECKOUT"
ASTRID = Path(__file__).resolve().parents[2]
_ARCHIVES: dict[str, Path] = {}
_exposed: Path | None = None


def vendored_runtime_commit() -> str:
    """The Runtime commit the vendored workspace client was produced from."""
    lock = ASTRID / "runtime.lock.json"
    return json.loads(lock.read_text(encoding="utf-8"))["source_commit"]


def _candidates() -> list[Path]:
    override = os.environ.get(ENV)
    if override:
        return [Path(override).expanduser()]
    roots = [ASTRID.parent]
    try:  # a linked worktree lives elsewhere; its main checkout's siblings are searched too
        common = subprocess.run(
            ["git", "-C", str(ASTRID), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            check=False, capture_output=True, text=True,
        )
    except OSError:
        common = None
    if common is not None and common.returncode == 0 and common.stdout.strip():
        roots.append(Path(common.stdout.strip()).parent.parent)
    return [root / "astrid-runtime" for root in dict.fromkeys(roots)]


def locate_runtime() -> Path | None:
    """The Runtime source tree, or None when there is none."""
    for candidate in _candidates():
        if (candidate / "runtime_protocol").is_dir():
            return candidate.resolve()
    return None


def runtime_checkout(commit: str | None = None) -> Path:
    """The Runtime source tree (as of ``commit`` when given); the one locator tests use."""
    root = locate_runtime()
    if root is None:
        unavailable(f"no Runtime checkout: set {ENV} to one (looked at {[str(c) for c in _candidates()]})")
    if commit is None:
        return root
    if commit not in _ARCHIVES:
        pinned = subprocess.run(["git", "-C", str(root), "cat-file", "-e", f"{commit}^{{commit}}"],
                                check=False, capture_output=True)
        archive = subprocess.run(["git", "-C", str(root), "archive", "--format=tar", commit],
                                 check=False, capture_output=True) if pinned.returncode == 0 else pinned
        if archive.returncode != 0:
            unavailable(f"the Runtime checkout {root} has no commit {commit}")
        target = Path(tempfile.mkdtemp(prefix="astrid-runtime-archive-"))
        atexit.register(shutil.rmtree, target, ignore_errors=True)
        with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as tar:
            tar.extractall(target, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
        _ARCHIVES[commit] = target
    return _ARCHIVES[commit]


def use_runtime(commit: str | None = None) -> Path:
    """Locate the Runtime and make ``runtime_protocol`` importable from it.

    Without ``commit`` an already exposed tree is reused, so a pinned module and the fixtures it uses agree.
    """
    global _exposed
    if commit is None and _exposed is not None:
        return _exposed
    root = runtime_checkout(commit)
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    _exposed = _exposed or root
    return root


_HEX40 = re.compile(r"(?<![0-9a-fA-F])[0-9a-f]{40}(?![0-9a-fA-F])")


def _direct_url_commit(direct_url: str) -> str | None:
    """The commit a PEP 610 ``direct_url.json`` names, if any."""
    try:
        info = json.loads(direct_url)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(info, dict):
        return None
    vcs_info = info.get("vcs_info")
    if isinstance(vcs_info, dict):
        commit = vcs_info.get("commit_id")
        if isinstance(commit, str):
            return commit
    url = info.get("url")
    if not isinstance(url, str):
        return None
    # A GitHub archive URL ends in ``<sha>.tar.gz`` or ``<sha>.zip``; only the final
    # path segment may name the commit, not a directory further up.
    last = urlparse(url).path.rsplit("/", 1)[-1]
    match = _HEX40.search(last)
    return match.group(0) if match else None


def _direct_url_is_checkout(direct_url: str, runtime: Path) -> bool:
    """Whether a PEP 610 ``direct_url.json`` is a local install of ``runtime``.

    ``pip install <checkout>`` records ``{"dir_info": {}, "url": "file:///..."}``
    with no commit; the caller has separately verified the checkout's HEAD.
    """
    try:
        info = json.loads(direct_url)
    except (json.JSONDecodeError, TypeError):
        return False
    if not isinstance(info, dict):
        return False
    url = info.get("url")
    if not isinstance(url, str):
        return False
    parsed = urlparse(url)
    if parsed.scheme != "file" or parsed.netloc not in ("", "localhost"):
        return False
    return Path(unquote(parsed.path)).resolve() == runtime


def assert_runtime_origin(
    module_file: str | Path,
    runtime: str | Path,
    expected_commit: str,
    relative: str = "runtime_protocol/timeline_commit_store.py",
) -> None:
    """Assert ``module_file`` is the Runtime code of ``expected_commit``.

    Passes when the module is exactly ``runtime / relative``, or when it is the same
    relative path of an
    installed ``astrid-runtime`` distribution whose ``direct_url.json`` names
    ``expected_commit`` or is a local install of the checkout, and whose bytes
    equal the same path in the checkout.
    Anything else raises ``AssertionError`` naming the module, checkout and commit.
    """
    module_file = Path(module_file).resolve()
    runtime = Path(runtime).resolve()
    if module_file == runtime / relative:
        return
    origin = f"module {module_file} from checkout {runtime} at commit {expected_commit}"
    # Several astrid-runtime distributions may be importable: a source egg-info
    # in the checkout (no direct_url.json) shadows the installed dist-info. Only
    # a distribution whose root holds the module file can vouch for its bytes.
    installed = [
        distribution
        for distribution in importlib.metadata.distributions(name="astrid-runtime")
        if module_file.is_relative_to(Path(distribution.locate_file("")).resolve())
    ]
    if not installed:
        raise AssertionError(f"{origin}: no astrid-runtime distribution contains the module")
    failures = []
    for distribution in installed:
        direct_url = distribution.read_text("direct_url.json")
        if not direct_url:
            failures.append("the installed astrid-runtime has no direct_url.json")
            continue
        commit = _direct_url_commit(direct_url)
        if commit != expected_commit and (commit is not None or not _direct_url_is_checkout(direct_url, runtime)):
            failures.append(
                f"astrid-runtime direct_url.json names commit {commit!r}" if commit is not None
                else f"astrid-runtime direct_url.json neither names commit {expected_commit!r} nor points at the checkout"
            )
            continue
        installed_root = Path(distribution.locate_file("")).resolve()
        if module_file != installed_root / relative:
            failures.append(f"the module is not {relative} of the installed distribution")
            continue
        checkout_file = runtime / relative
        if not checkout_file.is_file():
            failures.append(f"the checkout has no {relative}")
            continue
        if module_file.read_bytes() != checkout_file.read_bytes():
            failures.append(f"installed {relative} differs from the checkout")
            continue
        return
    raise AssertionError(f"{origin}: {'; '.join(failures)}")


def initialize_runtime_realm(root: str | Path) -> Path:
    """Provision a missing fixture root through Runtime's canonical creator."""
    root = Path(root)
    if not root.exists():
        from runtime_protocol.store import RealmStore

        RealmStore.initialize(root).close()
    return root


def new_runtime_daemon(root: str | Path, *, commit: str | None = None, **kwargs: Any) -> Any:
    """A daemon, not yet started, on a realm provisioned through Runtime's creator."""
    use_runtime(commit)
    from runtime_protocol.daemon import RuntimeDaemon

    initialize_runtime_realm(root)
    return RuntimeDaemon(root, **kwargs)


EXECUTOR_SCOPES = ("handshake", "worker:execute", "tasks:read", "objects:read", "objects:write")


def executor_token(daemon: Any, executor_id: str) -> str:
    """A bearer bound to one executor id, without owner or registration scope.

    Since Runtime 8c9b77d every daemon hands out only the scoped shared worker credential
    (``daemon.worker_token``, actor ``astrid-pack-host``); it operates only an executor of that same id.
    A test that plays another executor provisions its own bound credential, as the Runtime's
    ``tests/runtime_credentials.py`` does, and registers the executor with the owner token.
    """
    token, _path = daemon.credentials.provision(executor_id, list(EXECUTOR_SCOPES))
    return token

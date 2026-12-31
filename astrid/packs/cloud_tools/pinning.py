"""The engine image's pin guard: the recipe's own lock pins, its constraints and its source patches.

``recipe.linux-cu130.json`` owns the engine image. Two facts about that engine must survive the
build rather than be re-derived by whatever a custom node's ``requirements.txt`` asks for:

* every pin of the recipe's own packaged lock — ``numpy``, ``protobuf``, ``transformers``, the
  ComfyUI packages and the torch wheels — is written into one constraints file, so no recipe node,
  overlay node or Agent dependency may replace, downgrade or re-resolve the engine underneath
  itself. The lock is the resolution of exactly those requirements, so constraining them to it is
  the same environment the recipe ships, not a second opinion about it; and
* every declared ``source_patches`` entry is applied in the recipe's own order, with the target's
  digest checked before and after, so a patch that does not fit the pinned revision fails the build
  instead of shipping a silently unpatched engine.

:func:`verify_versions` asks the same question once more, after every install has run and before
the image is sealed: a build whose interpreter no longer holds the lock's versions fails closed
rather than shipping an environment nobody approved.

Nothing here imports the Modal SDK, deploys, downloads or spends: it runs in the image's own build
layer, and every refusal is a :class:`PinRefusal`.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import os
import re
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping, Sequence

#: The one file inside the image that carries the engine lock's versions as pip constraints. Every
#: install the image runs — the engine's, a recipe node's, an overlay node's — reads it.
CONSTRAINTS_PATH = "/tmp/astrid-constraints.txt"
#: One ``name==version`` pin as the recipe's lock writes it. A local build tag (``+cu130``) is part
#: of the version, and a line's hash continuations and ``# via`` comments are not part of the pin.
_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\\]+)", re.MULTILINE)
#: The names the engine image's own base packages are pinned under. A node's ``requirements.txt``
#: never installs one of them: the engine already holds it, at the recipe lock's version.
PROTECTED_NAMES = ("comfy-aimdo", "comfy-kitchen", "numpy", "protobuf", "torch", "torchaudio",
                   "torchvision", "transformers")
#: The subset an overlay may not even *name* in its own ``pip_packages``. It is the packages a
#: bare, ``--no-deps`` install would move the build underneath itself — torch's CUDA wheels, the
#: ComfyUI packages and numpy. ``protobuf`` and ``transformers`` may be named, because a node that
#: declares them is usually right about needing them: every install the image runs is constrained
#: to the lock, so naming one installs the lock's version rather than a floating one.
REFUSED_NAMES = ("comfy-aimdo", "comfy-kitchen", "numpy", "torch", "torchaudio", "torchvision")
#: ``uuid`` is in the standard library, so it is never installed from a requirements file.
SKIPPED_NAMES = ("uuid",)


class PinRefusal(ValueError):
    """The engine image cannot hold the engine its recipe pins."""


def lock_pins(lock_text: str) -> dict[str, str]:
    """Every ``name==version`` pin the recipe's packaged lock declares, by lowercase name."""
    return {name.lower(): version for name, version in _PIN.findall(lock_text)}


def protected_pins(lock_text: str, wheels: Mapping[str, str]) -> list[str]:
    """The engine image's own packages at the recipe lock's versions, in one canonical order.

    ``wheels`` names the versions the recipe's own final wheels pin: the lock writes the torch
    wheels as URLs, so their version is read from the wheel entry rather than from a ``==`` pin.
    A name neither source pins is refused: an engine whose base package has no authoritative
    version cannot be guarded, and shipping it unguarded is what this module exists to prevent.
    """
    pins = lock_pins(lock_text)
    resolved: dict[str, str] = {}
    for name in PROTECTED_NAMES:
        version = wheels.get(name) or pins.get(name)
        if not version:
            raise PinRefusal(f"the recipe's packaged lock pins no {name}")
        resolved[name] = version
    return [f"{name}=={resolved[name]}" for name in PROTECTED_NAMES]


def requirements_filter_command(source: str, *, destination: str,
                                constraints: str = CONSTRAINTS_PATH) -> str:
    """One shell step: install a source's ``requirements.txt`` minus the engine image's own packages.

    The engine image already holds its lock's versions of these packages, so a source that lists one
    of them (as most custom nodes do) must not be handed a reason to replace, downgrade or
    re-resolve it. The install is constrained to the recipe's own lock as well, because a
    transitive dependency never appears in a requirements file and can still move a pinned package.

    One line: ``modal.Image.run_commands`` renders each step as a Dockerfile ``RUN``, and a newline
    inside one would end the instruction early.
    """
    excluded = "|".join((*SKIPPED_NAMES, *PROTECTED_NAMES))
    return (f"if [ -f {source}/requirements.txt ]; then "
            f"grep -viE '^[[:space:]]*({excluded})([[:space:]]|$|[=<>!~])' {source}/requirements.txt "
            f"> {destination} || true; "
            f"if [ -s {destination} ]; then pip install -c {constraints} -r {destination}; fi; fi")


def write_constraints(path: str | Path, pins: Iterable[str]) -> str:
    """Write the engine lock's pins as pip constraints, and return the text written."""
    lines = [pin.strip() for pin in pins if pin.strip()]
    if not lines:
        raise PinRefusal("the engine image's constraints list is empty")
    text = "".join(f"{pin}\n" for pin in lines)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return text


def read_constraints(path: str | Path = CONSTRAINTS_PATH) -> list[str]:
    """The pins one constraints file holds, in its own order."""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise PinRefusal(f"the engine image's constraints file {path} is unreadable: {exc}") from exc
    return [line for line in text.split("\n") if line]


def verify_versions(pins: Iterable[str]) -> dict[str, str]:
    """The versions this interpreter really has for ``pins``, or refuse the build.

    It runs after every install the image makes — the engine's, its nodes', the Agent's and any
    overlay's — and before the image is sealed, so an environment that no longer holds the recipe
    lock's versions is a failed build rather than a deployment nobody can reason about.
    """
    observed: dict[str, str] = {}
    for pin in pins:
        name, separator, expected = str(pin).partition("==")
        if not separator or not name or not expected:
            raise PinRefusal(f"an engine pin must be name==version: {pin!r}")
        try:
            found = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError as exc:
            raise PinRefusal(
                f"the engine image holds no {name}; the recipe's packaged lock pins {expected}") from exc
        if found != expected:
            raise PinRefusal(
                f"the engine image holds {name} {found}, not the recipe's pinned {expected}; "
                "fix the recipe's lock or the layer that moved it, never the check")
        observed[name] = found
    return observed


def apply_source_patches(patches: Sequence[Mapping[str, Any]], roots: Mapping[str, str], *,
                         package_root: str | Path | None = None) -> list[str]:
    """Replace every patched file ``patches`` names, in order, and report what was applied.

    ``roots`` names the container directory each recipe source was installed into, and
    ``package_root`` is the ``astrid`` package the recipe's ``replacement`` files are read from
    (they are packaged data, exactly as ``recipe.source_patches`` declares them).

    A file already holding its patched bytes is left alone, so re-running is a no-op; a file
    holding anything else than its pinned pre-patch bytes is refused, because the patch was
    written for a revision this image did not check out.
    """
    package = Path(package_root) if package_root is not None else _package_root()
    applied: list[str] = []
    for index, patch in enumerate(patches):
        source = str(patch["source"])
        where = _relative(str(patch["path"]), f"source_patches[{index}].path")
        root = roots.get(source)
        if root is None:
            raise PinRefusal(
                f"the source patch {index} names {source!r}, which the image does not install")
        target = _inside(Path(root), where, f"source_patches[{index}]")
        data = _replacement(package, patch, index)
        if _digest(target) == patch["sha256_after"]:
            continue
        current = _digest(target)
        if current != patch["sha256_before"]:
            raise PinRefusal(
                f"the {source} source at {where} holds {current or 'nothing'}, not the pinned "
                f"{patch['sha256_before']}: the image did not check out the revision this patch "
                "was written for")
        _atomic_write(target, data)
        if _digest(target) != patch["sha256_after"]:
            raise PinRefusal(f"the {source} source at {where} did not take its patch")
        applied.append(f"{source}:{where}")
    return applied


# -- internals -------------------------------------------------------------------------------------


def _package_root() -> Path:
    """The ``astrid`` package the recipe's packaged replacement files live in."""
    from astrid.core.foundation.paths import PACKAGE_ROOT

    return PACKAGE_ROOT


def _relative(value: str, what: str) -> str:
    path = PurePosixPath(value)
    if ("\\" in value or not value or path.is_absolute() or path.as_posix() != value
            or any(part in ("", ".", "..") for part in path.parts)):
        raise PinRefusal(f"{what} must be a normalized relative path: {value!r}")
    return value


def _inside(root: Path, relative: str, what: str) -> Path:
    path = root.joinpath(*PurePosixPath(relative).parts)
    if os.path.commonpath([str(path), str(root)]) != str(root):
        raise PinRefusal(f"{what} escapes {root}: {relative!r}")
    return path


def _replacement(package: Path, patch: Mapping[str, Any], index: int) -> bytes:
    """The packaged bytes one patch declares, checked against the digest the recipe seals them with."""
    replacement = patch.get("replacement")
    if not isinstance(replacement, str):
        raise PinRefusal(f"source_patches[{index}] names no replacement file")
    path = _inside(package, _relative(replacement, f"source_patches[{index}].replacement"),
                   f"source_patches[{index}].replacement")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise PinRefusal(f"the packaged replacement {path} is unreadable: {exc}") from exc
    observed = hashlib.sha256(data).hexdigest()
    if observed != patch.get("sha256_after"):
        raise PinRefusal(
            f"the packaged replacement {path} is {observed}, not its pinned sha256_after")
    return data


def _digest(path: Path) -> str | None:
    """The digest of a regular file, or ``None`` when there is nothing to digest."""
    try:
        payload = path.read_bytes()
    except OSError:
        return None
    return hashlib.sha256(payload).hexdigest()


def _atomic_write(path: Path, data: bytes) -> None:
    """Replace one file with ``data`` in one rename, so a failed write leaves the original."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


__all__ = [
    "CONSTRAINTS_PATH",
    "PROTECTED_NAMES",
    "PinRefusal",
    "SKIPPED_NAMES",
    "apply_source_patches",
    "lock_pins",
    "protected_pins",
    "read_constraints",
    "requirements_filter_command",
    "verify_versions",
    "write_constraints",
]

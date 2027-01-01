"""Installed finite target helpers for the canonical runner; no transport/provider.

This module is invoked ON THE TARGET by ExecutionContext.run. Its filesystem and
subprocess operations must never be called by a controller for a remote root.
Service hosting is deliberately A2's engine_execution responsibility. This module
contains neither a model downloader nor a second environment installer.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tomllib
from urllib.request import urlopen
from pathlib import Path

from . import engine_recipe as recipes
from .engine_contracts import (
    EngineError,
    IntegrityError,
    RecipeValidationError,
    UnsafePathError,
)
from .engine_runner import _HELPER_SCHEMA, _json, _object_info_sha256, _root, _sha, helper_manifest

_OPERATIONS = {"identity", "empty-source", "node-lock", "lock-inputs", "commit-lock",
               "stage-whisper-artifacts",
               "install-locks", "environment-spec", "cleanup-legacy-model-links",
               "declared-source-modifications", "apply-source-patches", "verify-source-patches",
               "reset-environment"}
_ENV_OPERATIONS = {"node-lock", "lock-inputs", "commit-lock", "install-locks", "environment-spec",
                   "stage-whisper-artifacts",
                   "reset-environment"}

# Audited from https://pypi.org/pypi/openai-whisper/20250625/json. Keep the
# sdist URL and digest together so resolution cannot choose another artifact.
_WHISPER_SDIST = ("openai-whisper @ https://files.pythonhosted.org/packages/35/8e/"
                  "d36f8880bcf18ec026a55807d02fe4c7357da9f25aebd92f85178000c0dc/"
                  "openai_whisper-20250625.tar.gz#sha256="
                  "37a91a3921809d9f44748ffc73c0a55c9f366c85a3ef5c2ae0cc09540432eb96")
_WHISPER_BUILD_CONSTRAINTS = ("setuptools @ https://files.pythonhosted.org/packages/95/9c/"
                              "c510029fc6ef33a6275cd2c5d3cecd6613dfd6aa401d57c54f1c18852ccf/"
                              "setuptools-84.0.0-py3-none-any.whl#sha256="
                              "51a52592b3b99e102b609654876bd65f19f999935166d1352678931132b0c670\n")
_WHISPER_SDIST_URL = _WHISPER_SDIST.split(" @ ", 1)[1].split("#", 1)[0]
_WHISPER_SDIST_SHA256 = _WHISPER_SDIST.rsplit("=", 1)[1]
_WHISPER_WHEEL_URL = ("https://files.pythonhosted.org/packages/95/9c/c510029fc6ef33a6275cd2c5d3cecd6613dfd6aa401d57c54f1c18852ccf/"
                      "setuptools-84.0.0-py3-none-any.whl")
_WHISPER_WHEEL_SHA256 = _WHISPER_BUILD_CONSTRAINTS.rsplit("=", 1)[1].splitlines()[0]


def _models_base(root, models_root):
    """No explicit model root: <root>/models with no symlinks. An explicit volume cache is named as given."""
    if models_root is None:
        return str(_safe(root, "models"))
    from .engine_runner import _models_root
    return _models_root(str(root), models_root)


def _model_link_matches(link, destination):
    """The link points exactly at the destination, and the destination is not itself redirected."""
    destination = Path(destination)
    return (link.is_symlink()
            and os.path.abspath(link.parent / os.readlink(link)) == str(destination)
            and not destination.is_symlink()
            and (not destination.exists() or destination.is_dir()))


def _safe(root, *relative):
    path = root.joinpath(*relative)
    # Check EVERY existing component, including the root. Files/dirs generated
    # here are never permitted to traverse a target symlink.
    for part in (path, *path.parents):
        if part.is_symlink():
            raise UnsafePathError("target helper path traverses a symlink")
    if not path.is_relative_to(root):
        raise UnsafePathError("target helper path escapes installation")
    return path


def _atomic(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".writing")
    if temporary.is_symlink():
        raise UnsafePathError("unsafe target helper temporary file")
    with temporary.open("wb") as output:
        output.write(payload)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _verify_digest(path, expected):
    if not path.is_file() or _hash(path) != expected:
        raise IntegrityError("pinned Whisper artifact hash mismatch")


def _health_facts(health, object_info, required_nodes):
    """Pure evidence projection for A2 AFTER owned same-origin HTTP probes.

    A2 supplies parsed JSON only after successful bounded, redirect-free HTTP
    responses from the exact owned process. The full object_info body stays on
    the target; the command protocol carries only this bounded projection.
    """
    digest = None
    if isinstance(object_info, dict):
        try:
            digest = _object_info_sha256(object_info)
        except (ValueError, TypeError, UnicodeError):
            pass
    return {"healthy": isinstance(health, dict) and digest is not None,
            "object_info_sha256": digest,
            "required_nodes_present": digest is not None and all(n in object_info for n in required_nodes)}


def _entries(text):
    """Read uv pip-compile hash-bearing logical requirements, fail closed."""
    result, pending = [], ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        pending += " " + stripped.removesuffix("\\").strip()
        if stripped.endswith("\\"):
            continue
        value, pending = pending.strip(), ""
        if value.startswith("--"):
            raise IntegrityError("requirements lock contains an unsupported directive")
        hashes = re.findall(r"(?:^|\s)--hash=sha256:([0-9a-f]{64})(?=\s|$)", value)
        requirement = re.sub(r"\s+--hash=sha256:[0-9a-f]{64}(?=\s|$)", "", value).strip()
        if (not hashes or "--hash" in requirement or "\\" in requirement
                or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[^\]]+\])?\s*(?:==|@)", requirement)):
            raise IntegrityError("requirements lock lacks exact hash-bearing requirements")
        result.append((requirement, hashes, value))
    if pending or not result:
        raise IntegrityError("requirements lock is empty or incomplete")
    return result


def _canonicalize_whisper_lock(text):
    """Replace uv's staged local source reference with the portable pinned identity."""
    lines = text.splitlines()
    entries, spans = [], []
    start, pending = None, ""
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if start is None:
            start = index
        pending += " " + stripped.removesuffix("\\").strip()
        if stripped.endswith("\\"):
            continue
        entries.append(pending.strip())
        spans.append((start, index))
        start, pending = None, ""
    if start is not None:
        raise IntegrityError("requirements lock is empty or incomplete")

    whisper = [(i, entry) for i, entry in enumerate(entries)
               if re.match(r"openai[-_]whisper\s*(?:@|==)", entry, re.I)]
    if len(whisper) != 1:
        raise IntegrityError("compiled lock lacks the pinned Whisper entry")
    entry_index, entry = whisper[0]
    parsed = _entries(entry)
    if len(parsed) != 1:
        raise IntegrityError("compiled lock has an invalid Whisper entry")
    _, hashes, _ = parsed[0]
    source = re.search(r"^openai[-_]whisper\s*@\s*(\S+)", entry, re.I)
    expected_local = re.compile(r"^file:///.+openai_whisper-20250625\.tar\.gz#sha256=([0-9a-f]{64})$", re.I)
    local = expected_local.fullmatch(source.group(1)) if source else None
    if (not local or local.group(1).lower() != _WHISPER_SDIST_SHA256
            or hashes != [_WHISPER_SDIST_SHA256]):
        raise IntegrityError("compiled lock has an altered Whisper source or hash")
    first, last = spans[entry_index]
    lines[first:last + 1] = [_WHISPER_SDIST + " --hash=sha256:" + _WHISPER_SDIST_SHA256]
    result = "\n".join(lines) + "\n"
    final_entries = _entries(result)
    names = []
    for requirement, _, _ in final_entries:
        match = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", requirement)
        if not match:
            raise IntegrityError("portable Whisper lock contains an invalid requirement")
        names.append(match.group(1).lower().replace("_", "-").replace(".", "-"))
    if len(names) != len(set(names)):
        raise IntegrityError("portable Whisper lock contains duplicate requirements")
    if re.search(r"(?im)^\s*\S+\s*@\s*(?:file:|[A-Za-z]:[\\/]|/)", result):
        raise IntegrityError("portable Whisper lock contains a local path")
    return result


def receipt_name(wheel_name):
    return f"install-receipt-{wheel_name}.json"


def _paths(root, environment):
    directory = _safe(root, ".astrid-engine", "environments", environment.name)
    return directory, _safe(root, ".astrid-engine", "environments", environment.name, "requirements.lock")


def _lock_identity(recipe, environment, lock, *, digest=None):
    return {"schema": "astrid.requirements-lock.v1", "environment": environment.name,
            "recipe_sha256": recipes.recipe_digest(recipe),
            "requirements_lock_sha256": _hash(lock) if digest is None else digest}


def _validate_lock_identity(recipe, environment, lock, meta):
    _entries(lock.read_text(encoding="utf-8"))
    expected = _lock_identity(recipe, environment, lock)
    actual = json.loads(meta.read_text()) if meta.is_file() else None
    # Older releases persisted helper_sha256 here. It described the writer,
    # not the lock inputs, so accept and ignore it during the transition.
    acceptable_keys = set(expected) | {"helper_sha256"}
    if (not isinstance(actual, dict) or set(actual) not in (set(expected), acceptable_keys)
            or any(actual[key] != value for key, value in expected.items())):
        raise IntegrityError("persisted requirements lock has no matching input identity")
    if environment.requirements.mode == "packaged" and _hash(lock) != environment.requirements.packaged_lock.sha256:
        raise IntegrityError("target requirements lock differs from packaged lock")


def _validate_lock(recipe, environment, root):
    directory, lock = _paths(root, environment)
    meta = _safe(root, ".astrid-engine", "environments", environment.name, "lock.json")
    _validate_lock_identity(recipe, environment, lock, meta)
    return directory, lock


# Shared static snippet: sha256 of an installed distribution's own RECORD file.
_RECORD_SHA = r'''
import hashlib
def record_sha256(distribution):
    records = [f for f in (distribution.files or ()) if f.name == 'RECORD' and len(f.parts) == 2]
    assert len(records) == 1
    return hashlib.sha256(distribution.locate_file(records[0]).read_bytes()).hexdigest()
'''

# Static code run in the selected environment right after a hash-pinned install.
# It only reports each installed wheel's RECORD digest; the runner persists the
# install receipt. Never populated from recipe code.
_RECEIPT_SCRIPT = _RECORD_SHA + r'''
import importlib.metadata as metadata, json, sys
expected=json.loads(sys.argv[1])
digests={}
for name, wheel in expected['wheels'].items():
    distribution=metadata.distribution(name)
    assert distribution.version == wheel['version'], name
    digests[name]=record_sha256(distribution)
print(json.dumps({'record_sha256': digests}))
'''

# Static product verification code, executed in the selected environment. This
# is never populated from recipe code and does not install or repair anything.
_ENV_PROBE = _RECORD_SHA + r'''
import importlib, importlib.metadata as metadata, json, sys
from urllib.parse import unquote, urlsplit
from packaging.requirements import Requirement
def receipt_matches(name, wheel, distribution):
    # uv records no hash in direct_url.json; the hash-pinned install verified the
    # bytes, so accept the runner's install receipt if it still describes this dist.
    try:
        with open(wheel['receipt'], 'rb') as stream:
            receipt=json.loads(stream.read())
        return (isinstance(receipt, dict)
                and receipt.get('name') == name
                and receipt.get('version') == wheel['version']
                and unquote(str(receipt.get('url',''))) == unquote(wheel['url'])
                and receipt.get('sha256') == wheel['sha256']
                and receipt.get('record_sha256') == record_sha256(distribution))
    except Exception:
        return False
expected=json.loads(sys.argv[1])
assert sys.version.split()[0] == expected['python']
versions={}
for text in expected['requirements']:
    req=Requirement(text)
    if req.marker and not req.marker.evaluate():
        continue
    if req.name.lower().replace('_','-') in expected['wheels']:
        continue
    installed=metadata.version(req.name)
    assert req.url is not None or installed in req.specifier, req.name
    versions[req.name]=installed
for name, wheel in expected['wheels'].items():
    distribution=metadata.distribution(name)
    assert distribution.version == wheel['version'], name
    direct=json.loads(distribution.read_text('direct_url.json') or '{}')
    assert unquote(direct.get('url','')) == unquote(wheel['url']), name
    archive=direct.get('archive_info',{})
    assert (archive.get('hashes',{}).get('sha256') == wheel['sha256'] or archive.get('hash') == 'sha256='+wheel['sha256']
            or receipt_matches(name, wheel, distribution)), name
    module=importlib.import_module(name)
    assert module.__version__ == wheel['version'], name
for constraint in expected['constraints']:
    req=Requirement(constraint)
    assert metadata.version(req.name) in req.specifier, req.name
for source in expected['sources']:
    for name in source['modules']:
        importlib.import_module(name)
    found=False
    for distribution in metadata.distributions():
        raw=distribution.read_text('direct_url.json')
        if raw and unquote(urlsplit(json.loads(raw).get('url','')).path).rstrip('/') == source['path']:
            found=True
    assert found, source['path']
if 'torch' in expected['wheels']:
    import torch, cv2
    assert torch.version.cuda == expected['cuda']
    assert not torch.cuda.is_initialized()
print(json.dumps({'valid': True}))
'''


def _environment_spec(recipe, environment, root):
    _, lock = _validate_lock(recipe, environment, root)
    directory, _ = _paths(root, environment)
    wheels = {w.name: {"version": w.version, "url": w.url, "sha256": w.sha256,
                       "receipt": str(directory / receipt_name(w.name))}
              for w in environment.final_wheels}
    expected = {"python": environment.python_version, "wheels": wheels,
                "constraints": list(environment.requirements.constraints),
                "requirements": [entry[0] for entry in _entries(lock.read_text())],
                "sources": [{"path": str(_safe(root, next(s.relative_path for s in recipe.sources
                                                         if s.name == install.source))),
                             "modules": list(install.check_modules)}
                            for install in environment.source_installs],
                "cuda": {"cu124": "12.4", "cu128": "12.8", "cu130": "13.0"}[recipe.platform.rsplit("-", 1)[1]]}
    # The runner executes the static probe through context.run, so EVERY child
    # process has the same context deadline, output bound and custody boundary.
    return {"expected": expected, "requirements_lock_sha256": _hash(lock)}


def dispatch(operation, payload):
    if operation not in _OPERATIONS:
        raise RecipeValidationError("unknown engine helper operation")
    keys = {"schema", "engine", "platform", "root", "recipe_sha256", "helper_sha256"}
    if operation in _ENV_OPERATIONS:
        keys.add("environment")
    if operation in {"empty-source", "declared-source-modifications", "apply-source-patches", "verify-source-patches"}:
        keys.add("source")
    if operation == "declared-source-modifications":
        keys.add("entries")
    if operation == "cleanup-legacy-model-links":
        keys.add("models_root")
    # `owner` is optional: when the runner supplies the declaring pack, the helper
    # re-selects exactly that contribution rather than re-discovering the engine by
    # bare stem; a request without it resolves the bare name exactly as before.
    if (not isinstance(payload, dict) or not keys <= set(payload) <= keys | {"owner", "admission"}
            or payload["schema"] != _HELPER_SCHEMA):
        raise RecipeValidationError("invalid engine helper request")
    owner = payload.get("owner", "")
    admission = recipes._target_admission(payload["admission"]) if "admission" in payload else None
    recipe = recipes._reload(f"{owner}.{payload['engine']}" if owner else payload["engine"],
                             payload["platform"], admission)
    windows_whisper_operations = {
        "lock-inputs", "commit-lock", "install-locks", "stage-whisper-artifacts"
    }
    windows_whisper = (
        recipe.platform == "windows-x86_64-cu130" and recipe.engine == "comfyui"
        and operation in windows_whisper_operations
    )
    if not recipe.platform.startswith("linux-") and not windows_whisper:
        raise RecipeValidationError("Linux helper requires a Linux recipe")
    digest = _sha(helper_manifest(recipe))
    if payload["recipe_sha256"] != recipes.recipe_digest(recipe) or payload["helper_sha256"] != digest:
        raise IntegrityError("engine helper code/data identity differs")
    root = Path(_root(payload["root"], recipe.platform))
    _safe(root)
    environment = None
    if operation in _ENV_OPERATIONS:
        environment = next((e for e in recipe.environments if e.name == payload["environment"]), None)
        if environment is None:
            raise RecipeValidationError("unknown named environment")
    if operation == "identity":
        facts = {"helper_sha256": digest}
    elif operation == "reset-environment":
        # The runner invalidates receipt.json before asking the target to
        # remove this environment, so a crash can only cause a safe rebuild.
        path = _safe(root, environment.relative_path)
        if path.exists():
            shutil.rmtree(path)
        facts = {"reset": True}
    elif operation == "empty-source":
        source = next((s for s in recipe.sources if s.name == payload["source"]), None)
        if source is None:
            raise RecipeValidationError("unknown source")
        if any(_safe(root, source.relative_path).iterdir()):
            raise IntegrityError("refusing to initialize a nonempty unowned source directory")
        facts = {"empty": True}
    elif operation in {"declared-source-modifications", "apply-source-patches", "verify-source-patches"}:
        source = next((s for s in recipe.sources if s.name == payload["source"]), None)
        if source is None:
            raise RecipeValidationError("unknown source")
        patches = [p for p in recipe.source_patches if p.source == source.name]
        if operation in {"apply-source-patches", "verify-source-patches"}:
            changed = False
            for patch in patches:
                path = _safe(root, source.relative_path, patch.path)
                try:
                    current = _hash(path)
                    if current == patch.sha256_after:
                        continue
                    if operation == "verify-source-patches" or current != patch.sha256_before:
                        raise IntegrityError(f"source patch digest mismatch: {source.name} {patch.path}", reason='source patch digest mismatch')
                    _, replacement = recipes._read_ref(recipes.DataRef(patch.replacement, patch.sha256_after),
                                                       allowed=admission)
                    _atomic(path, replacement)
                    if _hash(path) != patch.sha256_after:
                        raise IntegrityError(f"source patch digest mismatch: {source.name} {patch.path}", reason='source patch digest mismatch')
                    changed = True
                except OSError as exc:
                    raise IntegrityError(f"source patch unavailable: {source.name} {patch.path}", reason='source patch unavailable') from exc
            facts = {"changed": changed}
        else:
            allowed = set()
            for patch in patches:
                path = _safe(root, source.relative_path, patch.path)
                try:
                    if _hash(path) == patch.sha256_after:
                        allowed.add(" M " + patch.path)
                except OSError:
                    pass
            entries = payload["entries"]
            facts = {"valid": isinstance(entries, list) and bool(entries)
                     and all(isinstance(entry, str) and entry in allowed for entry in entries)}
    elif operation == "cleanup-legacy-model-links":
        comfy = next(source for source in recipe.sources if source.name == "comfyui")
        models_dir = _safe(root, comfy.relative_path, "models")
        base = Path(_models_base(root, payload["models_root"]))
        folders = sorted({model.destination.split("/", 1)[0]
                          for model in recipes._load_model_lock_ref(recipe.models_lock, allowed=admission).models})
        removed = []
        for name in folders:
            link = models_dir / name
            destination = base / name
            if _model_link_matches(link, destination):
                link.unlink()
                removed.append(name)
        facts = {"removed": removed}
    elif operation == "node-lock":
        ref = environment.node_lock
        if ref is None:
            raise RecipeValidationError("environment has no node lock")
        source = next(s for s in recipe.sources if s.name == ref.source)
        lock = _safe(root, source.relative_path, ref.path)
        if _hash(lock) != ref.sha256:
            raise IntegrityError("node lock bytes differ")
        nodes = tomllib.loads(lock.read_text())["nodepacks"]
        comfy = next(s for s in recipe.sources if s.name == "comfyui")
        for node in recipe.sources:
            prefix = comfy.relative_path + "/custom_nodes/"
            if node.relative_path.startswith(prefix):
                name = node.relative_path[len(prefix):]
                if nodes.get(name, {}).get("commit") != node.pin.revision:
                    raise IntegrityError("node lock commit differs from canonical source")
        facts = {"valid": True}
    elif operation == "lock-inputs":
        directory, lock = _paths(root, environment)
        meta = _safe(root, ".astrid-engine", "environments", environment.name, "lock.json")
        temporary = _safe(root, ".astrid-engine", "environments", environment.name, "requirements.lock.tmp")
        # A lock belonging to another recipe is disposable cache state. Clear
        # its metadata and both candidate/final lock files together before
        # producing inputs for the current recipe. Same-recipe corruption
        # still goes through validation below and is refused.
        if meta.is_file():
            previous = json.loads(meta.read_text())
            if isinstance(previous, dict) and previous.get("recipe_sha256") != recipes.recipe_digest(recipe):
                for stale in (lock, temporary, meta):
                    if stale.exists():
                        stale.unlink()
        if lock.exists():
            _validate_lock(recipe, environment, root)
        else:
            directory.mkdir(parents=True, exist_ok=True)
            if meta.exists():
                # A prior commit persisted identity before promotion. Reuse
                # those exact bytes; do not invoke the resolver on retry.
                if not temporary.is_file():
                    raise IntegrityError("interrupted requirements lock identity differs")
                _validate_lock_identity(recipe, environment, temporary, meta)
                _atomic(lock, temporary.read_bytes())
                _validate_lock(recipe, environment, root)
                return {"schema": _HELPER_SCHEMA, "operation": operation,
                        "facts": {"lock_exists": True}}
            req = environment.requirements
            if req.mode == "packaged":
                _, data = recipes._read_ref(req.packaged_lock, allowed=admission)
                _atomic(_safe(root, str(directory.relative_to(root)), "requirements.lock.tmp"), data)
            else:
                lines = list(req.constraints)
                if (recipe.engine == "comfyui" and recipe.platform == "windows-x86_64-cu130"
                        and req.mode == "resolve-once"):
                    lines = [line for line in lines if not line.lower().startswith("openai-whisper==")]
                    lines.append(_WHISPER_SDIST)
                lines += [f"{w.name} @ {w.url}" for w in environment.final_wheels]
                for source_path in req.input_paths:
                    source = next(s for s in recipe.sources if s.name == source_path.source)
                    path = _safe(root, source.relative_path, source_path.path)
                    if not path.is_file():
                        raise IntegrityError("requirements input is absent")
                    if path.name == "pyproject.toml":
                        lines += tomllib.loads(path.read_text()).get("build-system", {}).get("requires", [])
                _atomic(_safe(root, str(directory.relative_to(root)), "requirements.in"),
                        ("\n".join(lines) + "\n").encode())
        if (recipe.engine == "comfyui" and recipe.platform == "windows-x86_64-cu130"
                and environment.requirements.mode == "resolve-once"):
            _atomic(_safe(root, str(directory.relative_to(root)), "whisper-build-constraints.lock"),
                    _WHISPER_BUILD_CONSTRAINTS.encode())
        facts = {"lock_exists": lock.exists()}
    elif operation == "commit-lock":
        directory, lock = _paths(root, environment)
        if lock.exists():
            _validate_lock(recipe, environment, root)
        else:
            temporary = _safe(root, str(directory.relative_to(root)), "requirements.lock.tmp")
            payload_text = temporary.read_text(encoding="utf-8")
            if recipe.engine == "comfyui" and recipe.platform == "windows-x86_64-cu130" and environment.requirements.mode == "resolve-once":
                path = _safe(root, str(directory.relative_to(root)), "whisper-artifacts", "openai_whisper-20250625.tar.gz")
                _verify_digest(path, _WHISPER_SDIST_SHA256)
                payload_text = _canonicalize_whisper_lock(payload_text)
                payload_bytes = payload_text.encode()
                _atomic(temporary, payload_bytes)
            else:
                payload_bytes = temporary.read_bytes()
            _entries(payload_bytes.decode())
            if environment.requirements.mode == "packaged" and hashlib.sha256(payload_bytes).hexdigest() != environment.requirements.packaged_lock.sha256:
                raise IntegrityError("packaged requirements lock mismatch")
            meta = _safe(root, str(directory.relative_to(root)), "lock.json")
            if meta.exists():
                _validate_lock_identity(recipe, environment, temporary, meta)
            # Bind the candidate before promoting it. A crash after this write
            # leaves the unchanged candidate reusable, never an unbound lock.
            _atomic(meta,
                    _json(_lock_identity(recipe, environment, lock,
                                        digest=hashlib.sha256(payload_bytes).hexdigest())).encode())
            _atomic(lock, payload_bytes)
        facts = {"requirements_lock_sha256": _hash(lock)}
    elif operation == "stage-whisper-artifacts":
        if not (recipe.engine == "comfyui" and recipe.platform == "windows-x86_64-cu130"
                and environment.requirements.mode == "resolve-once"):
            raise RecipeValidationError("Whisper artifact staging is Windows resolve-once only")
        directory = _safe(root, ".astrid-engine", "environments", environment.name)
        directory.mkdir(parents=True, exist_ok=True)
        artifacts_dir = _safe(root, str(directory.relative_to(root)), "whisper-artifacts")
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        artifacts = (("openai_whisper-20250625.tar.gz", _WHISPER_SDIST_URL, _WHISPER_SDIST_SHA256),
                     ("setuptools-84.0.0-py3-none-any.whl", _WHISPER_WHEEL_URL, _WHISPER_WHEEL_SHA256))
        staged = []
        for filename, url, expected in artifacts:
            path = _safe(root, str(directory.relative_to(root)), "whisper-artifacts", filename)
            try:
                _verify_digest(path, expected)
            except IntegrityError:
                temporary = path.with_name(path.name + ".download")
                if temporary.is_symlink():
                    raise UnsafePathError("unsafe Whisper artifact temporary file")
                digest = hashlib.sha256()
                try:
                    with urlopen(url, timeout=30) as response, temporary.open("wb") as output:
                        while True:
                            chunk = response.read(1024 * 1024)
                            if not chunk:
                                break
                            digest.update(chunk)
                            output.write(chunk)
                        output.flush()
                        os.fsync(output.fileno())
                    if digest.hexdigest() != expected:
                        raise IntegrityError("pinned Whisper artifact hash mismatch")
                    temporary.replace(path)
                finally:
                    if temporary.exists():
                        temporary.unlink()
            staged.append(path)
        sdist, wheel = staged
        requirements = _safe(root, str(directory.relative_to(root)), "requirements.in")
        original = requirements.read_text(encoding="utf-8").splitlines()
        original = [line for line in original if not line.lower().startswith("openai-whisper")]
        original.append(f"openai-whisper @ {sdist.as_uri()}#sha256={_WHISPER_SDIST_SHA256}")
        _atomic(requirements, ("\n".join(original) + "\n").encode())
        local_constraint = _safe(root, str(directory.relative_to(root)), "whisper-compile-build-constraints.txt")
        _atomic(local_constraint, (f"setuptools @ {wheel.as_uri()}#sha256={_WHISPER_WHEEL_SHA256}\n").encode())
        facts = {"sdist_sha256": _hash(sdist), "setuptools_sha256": _hash(wheel)}
    elif operation == "install-locks":
        directory, lock = _validate_lock(recipe, environment, root)
        entries = _entries(lock.read_text())
        names = {w.name.lower().replace("_", "-") for w in environment.final_wheels}
        support = [row[2] for row in entries
                   if re.match(r"[A-Za-z0-9._-]+", row[0])[0].lower().replace("_", "-") not in names]
        wheels = [f"{w.name} @ {w.url} --hash=sha256:{w.sha256}" for w in environment.final_wheels]
        _atomic(_safe(root, str(directory.relative_to(root)), "support.lock"), ("\n".join(support) + "\n").encode())
        _atomic(_safe(root, str(directory.relative_to(root)), "wheels.lock"), ("\n".join(wheels) + "\n").encode())
        facts = {"requirements_lock_sha256": _hash(lock)}
    elif operation == "environment-spec":
        facts = _environment_spec(recipe, environment, root)
    else:
        raise RecipeValidationError("unknown engine helper operation")
    return {"schema": _HELPER_SCHEMA, "operation": operation, "facts": facts}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if len(argv) != 2 or len(argv[1]) > 65536:
            raise RecipeValidationError("expected bounded helper operation and JSON request")
        result = dispatch(argv[0], json.loads(argv[1]))
    except (EngineError, OSError, ValueError, KeyError, TypeError) as exc:
        # Context/runner retain bounded target diagnostics. Never echo attacker
        # controlled JSON, paths, command output or exception text.
        if len(argv) == 2 and argv[0] in _OPERATIONS:
            error_code = exc.code if isinstance(exc, EngineError) else "integrity_failed"
            reason = (exc.reason if isinstance(exc, EngineError) else None) or "target helper operation failed"
            print(_json({"schema": _HELPER_SCHEMA, "operation": argv[0],
                         "facts": {"error_code": error_code, "reason": reason}}))
            return 0
        print("engine target helper validation failed", file=sys.stderr)
        return 1
    print(_json(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

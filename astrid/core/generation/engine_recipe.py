"""Strict local-only loaders for packaged engine recipes, pins and model locks."""
from __future__ import annotations
import hashlib
import json
import math
import re
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Mapping
from urllib.parse import urlsplit

from .engine_contracts import (
    DataRef,
    EngineRecipe,
    EnvironmentSpec,
    HealthSpec,
    IntegrityError,
    ModelLock,
    ModelLockValidationError,
    ModelSpec,
    RecipeIndex,
    RecipeIndexEntry,
    RecipeError,
    RecipeValidationError,
    RequirementsSpec,
    SourceFileRef,
    SourceInstall,
    SourcePath,
    SourcePatch,
    SourcePin,
    SourceSpec,
    StartSpec,
    UnknownEngine,
    UnsafePathError,
    UnsupportedPlatform,
    WheelSpec,
)

if TYPE_CHECKING:
    from astrid.core.pack.canonical import BundledCatalog


_ROOT = Path(__file__).resolve().parents[2]
_ENGINE_POINT = "extensions/generation.engine"
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_REVISION = re.compile(r"^[0-9a-f]{40}$")
_ENGINE = re.compile(r"^[a-z][a-z0-9-]*$")
_PLATFORMS = {"linux-x86_64-cu124", "linux-x86_64-cu128", "linux-x86_64-cu130", "windows-x86_64-cu128", "windows-x86_64-cu130"}
_OWNER = re.compile(r"^[a-z][a-z0-9_]*$")
# A qualified engine names the contribution that declares it: ``<owner>.<engine>``.
_QUALIFIED_ENGINE = re.compile(r"^([a-z][a-z0-9_]*)\.([a-z][a-z0-9-]*)$")
_PACKS_REF = re.compile(r"^packs/([a-z][a-z0-9_]*)/.+$")
_PLACEHOLDERS = {"install_root", "python", "comfy_root", "models_root", "host", "port"}

# The platform a planning surface selects when the caller names none; ``engine_cli``'s
# ``--platform`` default and the bootstrap's sealed selection both read it here.
DEFAULT_PLATFORM = "linux-x86_64-cu130"
# R260.1: the bootstrap ZIP seals one selection receipt beside this module, so the packaged
# CLI binds the same selection identity without carrying pack.yaml or lock bytes.
_SELECTION_RECEIPT = Path(__file__).resolve().with_name("_bootstrap_selection.json")
_SELECTION_RECEIPT_SCHEMA = "astrid.engine-selection-receipt.v1"


def valid_engine_id(engine: object) -> bool:
    return isinstance(engine, str) and bool(_ENGINE.fullmatch(engine) or _QUALIFIED_ENGINE.fullmatch(engine))


def _object(value: Any, required: set[str], optional: set[str] | None = None, where: str = "object") -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RecipeValidationError(f"{where} must be an object", reason='recipe value must be an object')
    optional = set() if optional is None else optional
    missing, extra = required - value.keys(), value.keys() - required - optional
    if missing or extra:
        detail = []
        if missing: detail.append("missing " + ", ".join(sorted(missing)))
        if extra: detail.append("unknown " + ", ".join(sorted(extra)))
        raise RecipeValidationError(f"{where}: " + "; ".join(detail), reason='recipe object has missing or unknown fields')
    return value


def _string(value: Any, where: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value):
        raise RecipeValidationError(f"{where} must be a {'non-empty ' if nonempty else ''}string", reason='recipe value must be a string with the required content')
    return value


def _array(value: Any, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise RecipeValidationError(f"{where} must be an array", reason='recipe value must be an array')
    return value


def _digest(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise RecipeValidationError(f"{where} must be a lowercase SHA-256 digest", reason='recipe digest must be a lowercase SHA-256 digest')
    return value


def _relative(value: Any, where: str) -> str:
    raw = _string(value, where)
    path = PurePosixPath(raw)
    if ("\\" in raw or ":" in raw or path.is_absolute() or
            any(part in {"", ".", ".."} for part in raw.split("/"))):
        raise UnsafePathError(f"{where} must be a safe normalized POSIX relative path", reason='recipe path must be a safe normalized POSIX relative path')
    return raw


def _https(value: Any, where: str) -> str:
    raw = _string(value, where)
    parsed = urlsplit(raw)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise RecipeValidationError(f"{where} must be credential-free HTTPS", reason='recipe URL must be credential-free HTTPS')
    return raw


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RecipeValidationError(f"packaged JSON is unreadable: {path.name}", reason='packaged JSON is unreadable') from exc


def _resolve_ref(raw: Any, where: str) -> DataRef:
    obj = _object(raw, {"path", "sha256"}, where=where)
    return DataRef(_relative(obj["path"], where + ".path"), _digest(obj["sha256"], where + ".sha256"))


@dataclass(frozen=True)
class _Admission:
    """One admitted snapshot: each admitted owner's tree and its declared resource handles."""

    owners: Mapping[str, Path]
    manifests: Mapping[str, str]
    handles: Mapping[str, str]

    def verify(self) -> None:
        for owner, root in self.owners.items():
            _owner_bytes(root / "pack.yaml", self.manifests[owner], root, f"packs/{owner}/pack.yaml")

    def transport(self) -> dict:
        # The declaration hash pins the recipe graph transitively. Do not send
        # an entire pack's unrelated resources in a bounded helper command.
        return {"roots": {owner: str(root) for owner, root in self.owners.items()},
                "manifests": dict(self.manifests),
                "declarations": {key: digest for key, digest in self.handles.items()
                                 if f"/{_ENGINE_POINT}/" in key and key.endswith(".yaml")}}


def _target_admission(raw: Any) -> _Admission:
    obj = _object(raw, {"roots", "manifests", "declarations"}, where="admission")
    roots, manifests, declarations = obj["roots"], obj["manifests"], obj["declarations"]
    if (not all(isinstance(item, dict) for item in (roots, manifests, declarations))
            or not roots or roots.keys() != manifests.keys()
            or any(not _OWNER.fullmatch(owner) or not isinstance(path, str) or not Path(path).is_absolute()
                   for owner, path in roots.items())
            or any(not isinstance(digest, str) or not _DIGEST.fullmatch(digest)
                   for digest in (*manifests.values(), *declarations.values()))):
        raise RecipeValidationError("invalid engine helper request")
    return _Admission(MappingProxyType({owner: Path(path) for owner, path in roots.items()}),
                      MappingProxyType(manifests), MappingProxyType(declarations))


def _packs_owner(path: str) -> str | None:
    """The owner a package-relative ``packs/<owner>/...`` ref names."""
    match = _PACKS_REF.fullmatch(path)
    return match.group(1) if match else None


def _check_ref_selection(ref: DataRef, allowed: _Admission | None) -> None:
    if allowed is None:
        return
    owner = _packs_owner(ref.path)
    if owner is None or owner not in allowed.owners:
        raise RecipeValidationError(f"resource is not declared by the selected pack catalog: {ref.path}", reason='resource is not declared by the selected pack catalog')
    handle = allowed.handles.get(ref.path)
    if handle is not None and ref.sha256 != handle:
        raise IntegrityError(f"selected pack resource digest differs from declaration: {ref.path}", reason='selected pack resource digest differs from declaration')


def _owner_file(path: Path, root: Path, where: str) -> Path:
    """Resolve one regular file inside an owner's tree; links and escapes are refused."""
    try:
        resolved = path.resolve(strict=True)
        inside = resolved.is_relative_to(root.resolve())
    except OSError as exc:
        raise IntegrityError(f"packaged data is unavailable: {where}", reason='packaged data is unavailable') from exc
    if not inside or path.is_symlink() or not resolved.is_file():
        raise UnsafePathError(f"packaged data path escapes Astrid: {where}", reason='packaged data path escapes the package')
    return resolved


def _owner_bytes(path: Path, sha256: str, root: Path, where: str) -> tuple[Path, bytes]:
    """Bytes of one regular file inside an owner's tree, held to an exact digest."""
    resolved = _owner_file(path, root, where)
    try:
        payload = resolved.read_bytes()
    except OSError as exc:
        raise IntegrityError(f"packaged data is unavailable: {where}", reason='packaged data is unavailable') from exc
    if hashlib.sha256(payload).hexdigest() != sha256:
        raise IntegrityError(f"packaged data digest mismatch: {where}", reason='packaged data digest mismatch')
    return resolved, payload


def _read_ref(ref: DataRef, *, allowed: _Admission | None = None) -> tuple[Path, bytes]:
    """Digest-verified bytes of one packaged ref, read only from its owner's admitted tree."""
    root, path = _ROOT, _ROOT / ref.path
    if allowed is not None:
        _check_ref_selection(ref, allowed)
        root = allowed.owners[_packs_owner(ref.path)]
        path = root.joinpath(*ref.path.split("/")[2:])
    return _owner_bytes(path, ref.sha256, root, ref.path)


def _parse_pins(raw: Any) -> dict[str, SourcePin]:
    obj = _object(raw, {"schema", "sources"}, {"includes"}, where="pins")
    if obj["schema"] != "astrid.engine-pins.v1" or not isinstance(obj["sources"], dict):
        raise RecipeValidationError("pins schema must be astrid.engine-pins.v1 with a source map")
    result = {}
    for name, value in obj["sources"].items():
        if not isinstance(name, str) or not name:
            raise RecipeValidationError("pin keys must be non-empty strings")
        pin = _object(value, {"repository", "revision"}, {"version"}, where=f"pins.sources.{name}")
        if "version" in pin and (not isinstance(pin["version"], str) or not pin["version"].strip()):
            raise RecipeValidationError(f"pins.sources.{name}.version must be a non-empty string", reason='pin version must be a non-empty string')
        repository = _https(pin["repository"], f"pins.sources.{name}.repository")
        revision = _string(pin["revision"], f"pins.sources.{name}.revision")
        if not _REVISION.fullmatch(revision):
            raise RecipeValidationError(f"pins.sources.{name}.revision must be a full lowercase Git commit", reason='pin revision must be a full lowercase Git commit')
        result[name] = SourcePin(repository, revision)
    return result


def _selected_resources(registry: BundledCatalog | None) -> _Admission | None:
    """The admitted snapshot a selection may read: admitted owners, their trees and declared resources.

    Nothing outside it is consulted, so an admitted contribution never falls back
    to a same-named bundled file. Every admitted owner must still be the bytes
    admitted, and every declared resource must stay inside its owner's tree.
    """
    if registry is None:
        return None
    owners: dict[str, Path] = {}
    manifests: dict[str, str] = {}
    handles: dict[str, str] = {}
    for entry in registry.ordered_entries:
        root = Path(entry.root)
        owners[entry.id] = root
        manifests[entry.id] = entry.manifest.sha256
        for handle in entry.resources:
            if not handle.resolved.is_relative_to(root):
                raise UnsafePathError(f"selected resource escapes its owner: {handle.path}", reason='selected resource escapes its owner')
            key = f"packs/{entry.id}/{handle.path}"
            if key in handles and handles[key] != handle.sha256:
                raise IntegrityError(f"conflicting selected resource digests: {key}", reason='conflicting selected resource digests')
            handles[key] = handle.sha256
    admission = _Admission(MappingProxyType(owners), MappingProxyType(manifests), MappingProxyType(handles))
    admission.verify()
    return admission


def _load_pins(ref: DataRef, *, allowed: _Admission | None = None,
               active: tuple[str, ...] = ()) -> tuple[dict[str, SourcePin], tuple[DataRef, ...]]:
    if ref.path in active:
        raise RecipeValidationError(f"cyclic pin set reference: {ref.path}", reason='cyclic pin set reference')
    _, payload = _read_ref(ref, allowed=allowed)
    try:
        raw = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RecipeValidationError(f"pins are invalid JSON: {ref.path}", reason='pins are invalid JSON') from exc
    parsed = _parse_pins(raw)
    refs = [ref]
    for item in _array(raw.get("includes", []), "pins.includes"):
        included = _resolve_ref(item, "pins.includes")
        imported, imported_refs = _load_pins(included, allowed=allowed, active=(*active, ref.path))
        overlap = parsed.keys() & imported.keys()
        if overlap:
            raise RecipeValidationError("duplicate pin authority: " + ", ".join(sorted(overlap)), reason='duplicate pin authority')
        parsed.update(imported)
        refs.extend(imported_refs)
    return parsed, tuple(refs)


def load_pin_set(ref: DataRef, *, registry: BundledCatalog | None = None) -> Mapping[str, SourcePin]:
    """Load only the explicitly hash-bound pin graph; never discover sibling pins."""
    if not isinstance(ref, DataRef):
        raise RecipeValidationError("load_pin_set requires a DataRef")
    parsed, _ = _load_pins(ref, allowed=_selected_resources(registry))
    return MappingProxyType(parsed)


def pin_set_refs(ref: DataRef) -> tuple[DataRef, ...]:
    """Verified transitive pin closure for the existing target helper identity."""
    if not isinstance(ref, DataRef):
        raise RecipeValidationError("pin_set_refs requires a DataRef")
    _, refs = _load_pins(ref)
    return refs


def _placeholder_check(values: list[str], where: str) -> None:
    for value in values:
        if not isinstance(value, str):
            raise RecipeValidationError(f"{where} values must be strings", reason='recipe placeholder values must be strings')
        for match in re.findall(r"\{([^{}]+)\}", value):
            if match not in _PLACEHOLDERS:
                raise RecipeValidationError(f"unknown recipe placeholder {{{match}}} in {where}", reason='unknown recipe placeholder')
        if "{" in re.sub(r"\{[^{}]+\}", "", value) or "}" in re.sub(r"\{[^{}]+\}", "", value):
            raise RecipeValidationError(f"malformed recipe placeholder in {where}", reason='malformed recipe placeholder')


def _load_recipe(ref: DataRef, index_engine: str, index_platform: str, *,
                 allowed: _Admission | None = None, owner: str = "") -> tuple[EngineRecipe, tuple[DataRef, ...]]:
    _, payload = _read_ref(ref, allowed=allowed)
    try:
        raw = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RecipeValidationError(f"recipe is invalid JSON: {ref.path}", reason='recipe is invalid JSON') from exc
    top = _object(raw, {"schema", "engine", "platform", "pins", "source_bindings", "environments", "primary_environment", "models_lock", "start", "health"}, {"source_patches"}, where="recipe")
    if top["schema"] != "astrid.engine-recipe.v1": raise RecipeValidationError("unknown recipe schema")
    engine = _string(top["engine"], "recipe.engine")
    platform = _string(top["platform"], "recipe.platform")
    if not _ENGINE.fullmatch(engine): raise RecipeValidationError("recipe.engine has invalid syntax")
    if platform not in _PLATFORMS: raise RecipeValidationError("recipe.platform is unsupported")
    if engine != index_engine or platform != index_platform: raise RecipeValidationError("recipe identity differs from index entry")
    pins_ref = _resolve_ref(top["pins"], "recipe.pins")
    pins, pin_refs = _load_pins(pins_ref, allowed=allowed)
    bindings = _array(top["source_bindings"], "recipe.source_bindings")
    sources, names, source_paths = [], set(), set()
    for i, binding_raw in enumerate(bindings):
        binding = _object(binding_raw, {"name", "pin", "relative_path"}, where=f"recipe.source_bindings[{i}]")
        name = _string(binding["name"], "source.name")
        key = _string(binding["pin"], "source.pin")
        if name in names: raise RecipeValidationError(f"duplicate source name: {name}", reason='duplicate source name')
        if key not in pins: raise RecipeValidationError(f"source references unknown pin: {key}", reason='source references unknown pin')
        relative_path = _relative(binding["relative_path"], "source.relative_path")
        if relative_path in source_paths: raise RecipeValidationError("duplicate source path")
        names.add(name)
        source_paths.add(relative_path)
        sources.append(SourceSpec(name, pins[key], relative_path))
    if not sources:
        raise RecipeValidationError("recipe must bind at least one source")
    patches, patch_keys = [], set()
    for item in _array(top.get("source_patches", []), "recipe.source_patches"):
        row = _object(item, {"source", "path", "sha256_before", "sha256_after", "replacement"}, where="source patch")
        source = _string(row["source"], "patch.source")
        path = _relative(row["path"], "patch.path")
        if source not in names or (source, path) in patch_keys:
            raise RecipeValidationError("unknown source or duplicate source patch")
        patch_keys.add((source, path))
        before = _digest(row["sha256_before"], "patch.sha256_before")
        after = _digest(row["sha256_after"], "patch.sha256_after")
        replacement = _relative(row["replacement"], "patch.replacement")
        if not replacement.startswith("packs/"):
            raise RecipeValidationError("patch replacement must be packaged data")
        _read_ref(DataRef(replacement, after), allowed=allowed)
        patches.append(SourcePatch(source, path, before, after, replacement))
    environments = []
    env_names = set()
    for i, env_raw in enumerate(_array(top["environments"], "recipe.environments")):
        where = f"recipe.environments[{i}]"
        env = _object(env_raw, {"name", "relative_path", "python_version", "uv_version", "requirements", "final_wheels", "node_lock", "source_installs"}, where=where)
        name = _string(env["name"], where + ".name")
        if name in env_names: raise RecipeValidationError(f"duplicate environment name: {name}", reason='duplicate environment name')
        env_names.add(name)
        req = _object(env["requirements"], {"mode", "packaged_lock", "input_paths", "constraints", "exclude_newer"}, where=where + ".requirements")
        mode = req["mode"]
        if mode not in {"packaged", "resolve-once"}: raise RecipeValidationError("unknown requirements mode")
        lock = _resolve_ref(req["packaged_lock"], where + ".packaged_lock") if req["packaged_lock"] is not None else None
        if lock is not None:
            _check_ref_selection(lock, allowed)
        inputs, input_keys = [], set()
        for j, item in enumerate(_array(req["input_paths"], where + ".input_paths")):
            row = _object(item, {"source", "path"}, where=f"{where}.input_paths[{j}]")
            if row["source"] not in names: raise RecipeValidationError("requirements input references unknown source")
            input_path = _relative(row["path"], "requirements input path")
            input_key = (row["source"], input_path)
            if input_key in input_keys: raise RecipeValidationError("duplicate requirements source path")
            input_keys.add(input_key)
            inputs.append(SourcePath(row["source"], input_path))
        constraints = tuple(_string(x, "requirements constraint") for x in _array(req["constraints"], where + ".constraints"))
        cutoff = req["exclude_newer"]
        if cutoff is not None:
            try:
                parsed = datetime.fromisoformat(_string(cutoff, "exclude_newer").replace("Z", "+00:00"))
                if parsed.utcoffset() is None: raise ValueError
            except ValueError as exc: raise RecipeValidationError("exclude_newer must be timezone-aware ISO8601") from exc
        if (mode == "packaged" and (lock is None or inputs or constraints or cutoff is not None)) or (mode == "resolve-once" and (lock is not None or not inputs or cutoff is None)):
            raise RecipeValidationError("requirements mode fields are inconsistent")
        wheels = []
        for j, wheel_raw in enumerate(_array(env["final_wheels"], where + ".final_wheels")):
            w = _object(wheel_raw, {"name", "version", "url", "sha256"}, where=f"{where}.final_wheels[{j}]")
            wheels.append(WheelSpec(_string(w["name"], "wheel.name"), _string(w["version"], "wheel.version"), _https(w["url"], "wheel.url"), _digest(w["sha256"], "wheel.sha256")))
        node_lock = None
        if env["node_lock"] is not None:
            nl = _object(env["node_lock"], {"source", "path", "sha256"}, where=where + ".node_lock")
            if nl["source"] not in names: raise RecipeValidationError("node_lock references unknown source")
            node_lock = SourceFileRef(nl["source"], _relative(nl["path"], "node_lock.path"), _digest(nl["sha256"], "node_lock.sha256"))
        installs = []
        for j, ins_raw in enumerate(_array(env["source_installs"], where + ".source_installs")):
            ins = _object(ins_raw, {"source", "argv", "check_modules"}, where=f"{where}.source_installs[{j}]")
            if ins["source"] not in names: raise RecipeValidationError("source install references unknown source")
            argv = tuple(_string(x, "source install argv") for x in _array(ins["argv"], "source install argv"))
            _placeholder_check(list(argv), "source install argv")
            installs.append(SourceInstall(ins["source"], argv, tuple(_string(x, "check module") for x in _array(ins["check_modules"], "check_modules"))))
        environments.append(EnvironmentSpec(name, _relative(env["relative_path"], "environment.relative_path"), _string(env["python_version"], "python_version"), _string(env["uv_version"], "uv_version"), RequirementsSpec(mode, lock, tuple(inputs), constraints, cutoff), tuple(wheels), node_lock, tuple(installs)))
    primary = _string(top["primary_environment"], "primary_environment")
    if primary not in env_names: raise RecipeValidationError("primary_environment does not name an environment")
    models_ref = _resolve_ref(top["models_lock"], "recipe.models_lock")
    _check_ref_selection(models_ref, allowed)
    start_raw = _object(top["start"], {"argv", "cwd", "env", "bind_host", "port"}, where="recipe.start")
    argv = tuple(_string(x, "start.argv") for x in _array(start_raw["argv"], "start.argv"))
    if not argv: raise RecipeValidationError("start.argv must not be empty")
    start_env = _object(start_raw["env"], set(start_raw["env"].keys()) if isinstance(start_raw["env"], dict) else set(), where="start.env")
    if any(not isinstance(k, str) or not isinstance(v, str) for k, v in start_env.items()): raise RecipeValidationError("start.env must map strings to strings")
    cwd = _string(start_raw["cwd"], "start.cwd")
    _placeholder_check([*argv, cwd, *start_env.values()], "start")
    if "{" not in cwd:
        cwd = _relative(cwd, "start.cwd")
    port = start_raw["port"]
    if type(port) is not int or not 1 <= port <= 65535: raise RecipeValidationError("start.port must be in 1..65535")
    if start_raw["bind_host"] != "127.0.0.1": raise RecipeValidationError("start.bind_host must be loopback")
    health_raw = _object(top["health"], {"path", "object_info_path", "required_nodes", "timeout_seconds", "poll_interval_seconds"}, where="recipe.health")
    nodes = tuple(_string(x, "required node") for x in _array(health_raw["required_nodes"], "health.required_nodes"))
    for field in ("path", "object_info_path"):
        value = health_raw[field]
        parsed_path = urlsplit(value) if isinstance(value, str) else None
        if (not isinstance(value, str) or not value.startswith("/") or value.startswith("//") or
                "\\" in value or "?" in value or "#" in value or
                parsed_path.scheme or parsed_path.netloc or parsed_path.query or parsed_path.fragment or
                ".." in value.split("/")):
            raise RecipeValidationError(f"health.{field} must be a safe same-origin absolute URL path", reason='health path must be a safe same-origin absolute URL path')
    timeout, interval = health_raw["timeout_seconds"], health_raw["poll_interval_seconds"]
    try:
        finite_timeout = type(timeout) in {int, float} and math.isfinite(timeout)
        finite_interval = type(interval) in {int, float} and math.isfinite(interval)
    except OverflowError:
        finite_timeout = finite_interval = False
    if (not finite_timeout or not finite_interval or
            timeout <= 0 or interval <= 0 or interval > timeout):
        raise RecipeValidationError("health timeouts must be positive and poll interval cannot exceed timeout")
    health = HealthSpec(health_raw["path"], health_raw["object_info_path"], nodes, float(timeout), float(interval))
    recipe = EngineRecipe(top["schema"], engine, platform, pins_ref, tuple(sources), tuple(environments),
                          primary, models_ref, StartSpec(argv, cwd, MappingProxyType(dict(start_env)),
                                                        "127.0.0.1", port), health, tuple(patches), owner=owner,
                          admission=allowed)
    return recipe, pin_refs


def declaration_paths() -> list[str]:
    """Package-relative paths of the generation.engine contributions that declare recipe rows."""
    return [m.relative_to(_ROOT).as_posix() for m in sorted((_ROOT / "packs").glob(f"*/{_ENGINE_POINT}/*.yaml"))]


def parse_recipe_declarations(text: str, where: str = "contribution") -> list[dict[str, str]]:
    """The ``recipes:`` rows of a generation.engine manifest: block-style ``platform``/``path``/``sha256``.

    A fixed-shape reader, so the helper closure needs no YAML library on a fresh release interpreter.
    """
    rows: list[dict[str, str]] = []
    inside = False
    for line in text.splitlines():
        if re.fullmatch(r"recipes:\s*", line):
            inside = True
        elif inside and line.strip() and not line[0].isspace():
            inside = False
        elif inside and line.strip():
            match = re.fullmatch(r"\s+(- )?(\w+): \"?([^\"\s]+)\"?\s*", line)
            if match is None: raise RecipeValidationError(f"{where}: unreadable recipes line", reason='unreadable recipes line')
            dash, key, value = match.groups()
            if dash: rows.append({})
            if not rows: raise RecipeValidationError(f"{where}: recipes row must start with '- '", reason='recipes row must start with a list marker')
            if key not in {"platform", "path", "sha256"}: raise RecipeValidationError(f"{where}: unknown {key}", reason='unknown recipes row field')
            rows[-1][key] = value
    for row in rows:
        if row.keys() != {"platform", "path", "sha256"}: raise RecipeValidationError(f"{where}: recipes row needs platform, path, sha256", reason='recipes row needs platform, path and sha256')
    return rows


def _declared_rows(allowed: _Admission | None = None) -> list[dict[str, Any]]:
    """Recipe rows declared by generation.engine contributions, each keyed by its declaring owner.

    A contribution's identity is its owner pack and manifest stem together. The
    stem alone names an engine only while one owner declares it. Given an
    admitted snapshot, only admitted owners' trees are read.
    """
    if allowed is None:
        found = [(manifest.parent.parent.parent.name, manifest)
                 for manifest in sorted((_ROOT / "packs").glob(f"*/{_ENGINE_POINT}/*.yaml"))]
    else:
        found = [(owner, manifest) for owner, root in sorted(allowed.owners.items())
                 for manifest in sorted(root.glob(f"{_ENGINE_POINT}/*.yaml"))]
    rows: list[dict[str, Any]] = []
    for owner, manifest in found:
        if allowed is None:
            try:
                # The owner's tree is the pack folder holding the contribution.
                payload = _owner_file(manifest, manifest.parent.parent.parent, manifest.name).read_bytes()
                text = payload.decode("utf-8")
            except (OSError, UnicodeDecodeError, IntegrityError) as exc:
                raise RecipeValidationError(f"engine contribution is unreadable: {manifest.name}", reason='engine contribution is unreadable') from exc
        else:
            # An admitted declaration is read only as the resource the snapshot declared.
            key = f"packs/{owner}/{_ENGINE_POINT}/{manifest.name}"
            handle = allowed.handles.get(key)
            if handle is None:
                raise RecipeValidationError(f"engine declaration is not declared by the selected pack catalog: {key}", reason='resource is not declared by the selected pack catalog')
            payload = _owner_bytes(manifest, handle, allowed.owners[owner], key)[1]
            text = payload.decode("utf-8")
        declaration_sha256 = hashlib.sha256(payload).hexdigest()
        for row in parse_recipe_declarations(text, manifest.name):
            rows.append({"engine": manifest.stem, "owner": owner, "platform": row["platform"],
                         "declaration_sha256": declaration_sha256,
                         "recipe": {"path": row["path"], "sha256": row["sha256"]}})
    return rows


def _index_rows(*, allowed: _Admission | None = None) -> list[dict[str, Any]]:
    rows, seen = [], set[tuple[str, str, str]]()
    for item in sorted(_declared_rows(allowed), key=lambda r: (r["engine"], r["owner"], r["platform"])):
        engine, owner, platform = item["engine"], item["owner"], item["platform"]
        if not _ENGINE.fullmatch(engine) or not _OWNER.fullmatch(owner) or platform not in _PLATFORMS:
            raise RecipeValidationError("invalid index engine/platform")
        if (owner, engine, platform) in seen:
            raise RecipeValidationError("more than one row for an engine and platform", reason='more than one engine row for a platform')
        seen.add((owner, engine, platform))
        rows.append(item)
    return rows


def _rows_for(engine: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows of the one contribution ``engine`` names.

    A qualified ``<owner>.<engine>`` names its declaring owner. A bare name is
    refused while more than one owner declares it, whatever their platforms.
    """
    qualified = _QUALIFIED_ENGINE.fullmatch(engine)
    if qualified:
        return [row for row in rows if (row["owner"], row["engine"]) == qualified.groups()]
    matches = [row for row in rows if row["engine"] == engine]
    owners = sorted({row["owner"] for row in matches})
    if len(owners) > 1:
        raise UnknownEngine(f"engine name {engine!r} is declared by more than one contribution: "
                            + ", ".join(f"{owner}.{engine}" for owner in owners)
                            + "; select a qualified engine", reason='ambiguous engine name')
    return matches


def _load_index(*, allowed: _Admission | None = None) -> RecipeIndex:
    rows = _index_rows(allowed=allowed)
    for engine in sorted({row["engine"] for row in rows}):
        _rows_for(engine, rows)  # an index entry is a bare name: it must name one contribution
    entries = []
    for item in rows:
        ref = _resolve_ref(item["recipe"], "index.recipe")
        _check_ref_selection(ref, allowed)
        entries.append(RecipeIndexEntry(item["engine"], item["platform"], ref, item["owner"]))
    return RecipeIndex("astrid.engine-index.v1", tuple(entries))


def load_recipe_index(*, registry: BundledCatalog | None = None) -> RecipeIndex:
    """The recipe index of the bundled declarations, or of one explicitly admitted catalog."""
    return _load_index(allowed=_selected_resources(registry))


def load_recipe(engine: str, platform: str, *, registry: BundledCatalog | None = None) -> EngineRecipe:
    """Select once by declared identity, optionally confined to an admitted snapshot.

    ``engine`` is a bare name or the qualified ``<owner>.<engine>`` of one
    contribution. The declarations are metadata, not filesystem discovery: only
    the selected recipe and its explicit refs are opened, each from its owner's
    admitted tree. A supplied catalog never falls back to a same-named file in
    an unadmitted or bundled pack.
    """
    return _select_recipe(engine, platform, _selected_resources(registry))[0]


def _reload(engine: str, platform: str, admission: _Admission | None) -> EngineRecipe:
    if admission is None:
        return load_recipe(engine, platform)
    admission.verify()
    return _select_recipe(engine, platform, admission)[0]


def _select_recipe(engine: str, platform: str, allowed: _Admission | None
                   ) -> tuple[EngineRecipe, dict[str, Any], tuple[DataRef, ...]]:
    if not valid_engine_id(engine):
        raise UnknownEngine('engine id has invalid syntax')
    matches = _rows_for(engine, _index_rows(allowed=allowed))
    if not matches:
        try:
            unadmitted = allowed is not None and bool(_rows_for(engine, _index_rows()))
        except RecipeError:
            unadmitted = False
        if unadmitted:
            raise UnknownEngine(f"engine contribution is declared by an owner the selected catalog does not admit: {engine}", reason='engine owner is not admitted')
        raise UnknownEngine('engine is not registered in the selected catalog')
    if platform not in _PLATFORMS or not any(item["platform"] == platform for item in matches):
        raise UnsupportedPlatform('engine does not support the requested platform')
    entry = next(item for item in matches if item["platform"] == platform)
    recipe, pins = _load_recipe(_resolve_ref(entry["recipe"], "index.recipe"), entry["engine"], platform,
                                allowed=allowed, owner=entry["owner"])
    return recipe, entry, pins


def _selection_inputs(engine: str, platform: str, allowed: _Admission | None
                      ) -> tuple[EngineRecipe, dict[str, Any], tuple[str, ...], list[DataRef]]:
    """One selected recipe with the lock refs and the owners that participate in its identity."""
    recipe, entry, pins = _select_recipe(engine, platform, allowed)
    locks = [recipe.models_lock]
    locks.extend(env.requirements.packaged_lock for env in recipe.environments if env.requirements.packaged_lock)
    paths = [entry["recipe"]["path"], *(ref.path for ref in pins), *(ref.path for ref in locks),
             *(patch.replacement for patch in recipe.source_patches)]
    owners = {recipe.owner}
    for path in paths:
        owner = _packs_owner(path)
        if owner is None:
            raise RecipeValidationError("selection resource has no pack owner")
        owners.add(owner)
    return recipe, entry, tuple(sorted(owners)), locks


def _owner_manifests(owners: tuple[str, ...], registry: BundledCatalog | None) -> dict[str, str]:
    """The pack manifest digest of every participating owner, from the registry or the installed tree."""
    if registry is not None:
        return {e.id: e.manifest.sha256 for e in registry.ordered_entries if e.id in owners}
    manifests = {}
    for owner in owners:
        root = _ROOT / "packs" / owner
        path = _owner_file(root / "pack.yaml", root, "pack.yaml")
        manifests[owner] = hashlib.sha256(path.read_bytes()).hexdigest()
    return manifests


def _sealed_selection() -> dict[str, Any] | None:
    """The bootstrap-sealed selection receipt, when this tree is a packaged CLI tempdir.

    A normal install carries none, and still reads pack.yaml and lock bytes directly.
    """
    try:
        raw = _SELECTION_RECEIPT.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise IntegrityError("bootstrap selection receipt is unreadable", reason='bootstrap selection receipt is unreadable') from exc
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise IntegrityError("bootstrap selection receipt is unreadable", reason='bootstrap selection receipt is unreadable') from exc
    receipt = _object(parsed, {"schema", "pack_manifests", "verified_locks"}, where="bootstrap selection receipt")
    if receipt["schema"] != _SELECTION_RECEIPT_SCHEMA:
        raise IntegrityError("unknown bootstrap selection receipt schema", reason='unknown bootstrap selection receipt schema')
    for field in ("pack_manifests", "verified_locks"):
        table = receipt[field]
        if not isinstance(table, dict) or not table:
            raise IntegrityError(f"bootstrap selection receipt has no {field}", reason='bootstrap selection receipt is incomplete')
        for key, value in table.items():
            _string(key, f"bootstrap selection receipt.{field} key")
            _digest(value, f"bootstrap selection receipt.{field}.{key}")
    return receipt


def selection_receipt_paths(engine: str, platform: str) -> tuple[str, ...]:
    """Package-relative pack.yaml and lock paths the sealed selection receipt covers."""
    _, _, owners, locks = _selection_inputs(engine, platform, None)
    return tuple(f"packs/{owner}/pack.yaml" for owner in owners) + tuple(ref.path for ref in locks)


def build_selection_receipt(engine: str, platform: str) -> dict[str, Any]:
    """The sealed selection receipt for one bootstrapped planning surface (R260.1).

    Verifies every lock ref and participating pack manifest against the installed tree, so the
    packaged CLI binds the identical selection identity without carrying their bytes.
    """
    _, _, owners, locks = _selection_inputs(engine, platform, None)
    for ref in locks:
        _read_ref(ref)
    return {"schema": _SELECTION_RECEIPT_SCHEMA,
            "pack_manifests": _owner_manifests(owners, None),
            "verified_locks": {ref.path: ref.sha256 for ref in locks}}


def load_recipe_selection(engine: str, platform: str, *, registry: BundledCatalog | None = None) -> tuple[EngineRecipe, str]:
    """Bind preview to exact declaration bytes and every participating pack manifest.

    The declaration transitively pins the raw recipe and its resource graph.
    This digest is separate from the canonical recipe/receipt content digest.
    """
    allowed = _selected_resources(registry)
    recipe, entry, owners, locks = _selection_inputs(engine, platform, allowed)
    sealed = _sealed_selection()
    # The loader already verified the recipe, transitive pins and patches. Locks
    # are normally deferred until execution; a release preview requires them now.
    # A packaged CLI has no lock bytes to read, so it checks the sealed digests.
    for ref in locks:
        if sealed is None:
            _read_ref(ref, allowed=allowed)
        elif sealed["verified_locks"].get(ref.path) != ref.sha256:
            raise IntegrityError(f"bootstrapped selection lock is unverified: {ref.path}", reason='packaged data digest mismatch')
    if sealed is None:
        manifests = _owner_manifests(owners, registry)
    else:
        manifests = {}
        for owner in owners:
            digest = sealed["pack_manifests"].get(owner)
            if digest is None:
                raise IntegrityError(f"bootstrapped selection manifest is unverified: {owner}", reason='packaged data is unavailable')
            manifests[owner] = digest
    identity = [f"{recipe.owner}.{recipe.engine}", platform, entry["declaration_sha256"], manifests]
    return recipe, hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _load_model_lock_ref(ref: DataRef, *, allowed: _Admission | None = None) -> ModelLock:
    _, payload = _read_ref(ref, allowed=allowed)
    try:
        raw = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelLockValidationError(f"model lock is invalid JSON: {ref.path}", reason='model lock is invalid JSON') from exc
    top = _object(raw, {"schema", "models"}, where="model lock")
    if top["schema"] != "astrid.models-lock.v1":
        raise ModelLockValidationError("unknown model lock schema")
    models, names, destinations = [], set(), set()
    for i, row_raw in enumerate(_array(top["models"], "model lock.models")):
        row = _object(row_raw, {"name", "repository", "revision", "path", "url", "destination", "bytes", "sha256"}, where=f"models[{i}]")
        name = _string(row["name"], "model.name")
        if name in names:
            raise ModelLockValidationError("duplicate model name")
        names.add(name)
        repo, revision, source_path, url = row["repository"], row["revision"], row["path"], row["url"]
        hf = all(value is not None for value in (repo, revision, source_path)) and url is None
        web = repo is None and revision is None and source_path is None and url is not None
        if not (hf ^ web):
            raise ModelLockValidationError("model must have exactly one valid source form")
        if hf:
            _string(repo, "model.repository")
            if not _REVISION.fullmatch(_string(revision, "model.revision")):
                raise ModelLockValidationError("model.revision must be an immutable lowercase commit")
            source_path = _relative(source_path, "model.path")
        else:
            url = _https(url, "model.url")
        destination = _relative(row["destination"], "model.destination")
        if destination in destinations:
            raise ModelLockValidationError("duplicate model destination")
        destinations.add(destination)
        size = row["bytes"]
        if type(size) is not int or size <= 0:
            raise ModelLockValidationError("model.bytes must be a positive integer")
        try:
            digest = _digest(row["sha256"], "model.sha256")
        except RecipeValidationError as exc:
            raise ModelLockValidationError(str(exc), reason='model digest must be a lowercase SHA-256 digest') from exc
        models.append(ModelSpec(name, repo, revision, source_path, url, destination, size, digest))
    return ModelLock(top["schema"], tuple(models))


def load_model_lock(ref: DataRef, *, registry: BundledCatalog | None = None) -> ModelLock:
    if not isinstance(ref, DataRef):
        raise ModelLockValidationError("load_model_lock requires a DataRef")
    try:
        return _load_model_lock_ref(ref, allowed=_selected_resources(registry))
    except (ModelLockValidationError, UnsafePathError):
        raise
    except RecipeValidationError as exc:
        raise ModelLockValidationError(str(exc), reason='model lock recipe validation failed') from exc


def load_recipe_model_lock(engine: str, platform: str, *, registry: BundledCatalog | None = None) -> ModelLock:
    recipe = load_recipe(engine, platform, registry=registry)
    return load_model_lock(recipe.models_lock, registry=registry)


def engine_source_revision(engine: str, platform: str, source: str, *, registry: BundledCatalog | None = None) -> str:
    recipe = load_recipe(engine, platform, registry=registry)
    for item in recipe.sources:
        if item.name == source:
            return item.pin.revision
    raise RecipeValidationError(f"{engine} has no pinned source named {source}", reason='engine has no pinned source with the requested name')


_IDENTITY_FIELDS = frozenset({"owner", "admission"})


def _plain(value: Any) -> Any:
    """Canonical JSON form. Identity a dataclass carries but the packaged document
    never contains (the declaring owner) is omitted, so a recipe's canonical digest
    stays exactly the digest of its on-disk bytes."""
    if is_dataclass(value):
        return {field.name: _plain(getattr(value, field.name)) for field in fields(value)
                if field.name not in _IDENTITY_FIELDS}
    if isinstance(value, Mapping):
        return {key: _plain(value[key]) for key in sorted(value)}
    if isinstance(value, (tuple, list)):
        return [_plain(item) for item in value]
    return value


def serialize_recipe(recipe: EngineRecipe) -> str:
    if not isinstance(recipe, EngineRecipe):
        raise RecipeValidationError("serialize_recipe requires an EngineRecipe")
    return json.dumps(_plain(recipe), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def serialize_model_lock(lock: ModelLock) -> str:
    if not isinstance(lock, ModelLock):
        raise ModelLockValidationError("serialize_model_lock requires a ModelLock")
    return json.dumps(_plain(lock), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def recipe_digest(recipe: EngineRecipe) -> str:
    payload = serialize_recipe(recipe).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def engine_health_required_nodes(recipe: EngineRecipe) -> tuple[str, ...]:
    """Nodes required for shared engine health, independent of workflows."""
    return tuple(node for node in recipe.health.required_nodes if node != "Apply Whisper")


__all__ = ["load_recipe_index", "load_recipe", "load_model_lock", "load_recipe_model_lock", "load_pin_set", "pin_set_refs",
           "engine_source_revision", "serialize_recipe", "serialize_model_lock", "recipe_digest",
           "engine_health_required_nodes", "build_selection_receipt", "selection_receipt_paths",
           "DEFAULT_PLATFORM"]

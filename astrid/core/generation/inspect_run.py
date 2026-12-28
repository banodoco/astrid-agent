"""Read-only inspection of one generation attempt, and canonical import of raw API JSON.

``astrid generate inspect`` answers "what did this run actually queue?" from the
evidence Astrid already wrote to disk: the compiled API prompt, every guide
(ControlNet / FunControl / ModelPatch / Reference), every sampler, every model
loader and every delivered artifact — plus clear warnings when a guide cannot
reach a sampler, is silently disabled (``strength == 0``), or an H3 reference
node wires ``ref_images.ref_image_0`` without the ``<Picture 1>`` prompt token
that binds it.

``astrid generate import`` is the canonical writer for a raw ComfyUI API JSON
file: it calls VibeComfy's shared ``import_workflow_bytes`` service and
publishes the ``workflow.py`` / ``workflow.vibe.json`` / ``source.json``
members, refusing to overwrite an existing bundle unless ``--replace`` is given.

Both entry points are offline and read-only except for the explicit ``import``
write; nothing here claims a machine, downloads a model or runs a graph. All
discovery resolves through the same Astrid runtime data root the ``failure``
command reads, so the two commands never disagree about where evidence lives.
"""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from glob import escape as _glob_escape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SCHEMA = "astrid.generation.inspect.v1"
RESULT_GLOB = "result-*.json"
ATTEMPT_NAME = "attempt.json"
RECEIPT_NAME = "failure-receipt.json"

#: Class-name substrings that mark a guide (conditioning/reference) node.
_GUIDE_MARKERS = ("controlnet", "funcontrol", "modelpatch", "reference")
#: Class-name substrings that mark a denoising sampler.
_SAMPLER_MARKERS = ("sampler",)
#: Class-name substrings that mark a model loader.
_MODEL_LOADER_MARKERS = ("loader",)
#: Input names that carry a guide's conditioning media, preferred in order.
_GUIDE_SOURCE_KEYS = (
    "control_video", "control_image", "controlnet_image", "image", "video", "mask",
)
#: Input names that carry a guide's weight, preferred in order.
_STRENGTH_KEYS = ("strength", "control_net_strength", "weight")
_START_KEYS = ("start_percent", "start_at")
_END_KEYS = ("end_percent", "end_at")
#: Input names that carry a loader's model filename, preferred in order.
_MODEL_NAME_KEYS = (
    "ckpt_name", "unet_name", "model_name", "vae_name", "clip_name", "lora_name",
    "control_net_name", "controlnet_name", "diffusion_model", "model", "name", "file",
)
#: The H3 reference node and the token its prompt must carry to bind its first image.
_H3_REFERENCE_CLASS = "MiniMaxH3ReferenceToVideo"
_H3_BINDING_TOKEN = "<Picture 1>"
#: Import diagnostics that name a class the offline schema could not resolve.
_MISSING_CLASS_CODES = frozenset({"unresolved_runtime_class", "unknown_class_type"})
_FULL_COMMIT = re.compile(r"[0-9a-fA-F]{40}")
_SLUG = re.compile(r"[^a-z0-9]+")


class InspectError(ValueError):
    """A target could not be located, read or imported."""


@dataclass(frozen=True, slots=True)
class Located:
    """One evidence document and how its location was chosen."""

    path: Path | None
    resolved_from: str
    payload: dict[str, Any]
    #: Set when the evidence has no local file (a Runtime readback); ``path`` is then None.
    source: str | None = None


# ---------------------------------------------------------------------------
# Small JSON helpers
# ---------------------------------------------------------------------------


def _dig(obj: Any, *keys: str) -> Any:
    """Walk a nested mapping by exact keys, returning ``None`` on any miss."""
    current = obj
    for key in keys:
        if not isinstance(current, Mapping):
            return None
        current = current.get(key)
    return current


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _str_or_none(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


# ---------------------------------------------------------------------------
# Target discovery — the same data root the ``failure`` command reads
# ---------------------------------------------------------------------------


def data_root(root: Path | str | None = None) -> Path:
    """The Astrid runtime data root, or the explicitly supplied one."""
    if root is not None:
        return Path(root)
    from astrid.sdk.storage_root import resolve_runtime_data_root

    try:
        resolved = resolve_runtime_data_root()
    except ValueError as exc:  # a symlinked or relative data root is a configuration refusal
        raise InspectError(str(exc)) from exc
    if resolved is None:
        raise InspectError("no Astrid runtime data root is configured")
    return Path(resolved)


def _newest(paths: Iterable[Path]) -> Path | None:
    rows: list[tuple[float, Path]] = []
    for path in paths:
        try:
            rows.append((path.stat().st_mtime, path))
        except OSError:
            continue
    return max(rows, key=lambda row: row[0])[1] if rows else None


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise InspectError(f"evidence file not found: {path}") from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InspectError(f"evidence file is not readable JSON: {path} ({type(exc).__name__})") from exc
    if not isinstance(payload, dict):
        raise InspectError(f"evidence file is not a JSON object: {path}")
    return payload


def _pick_within(directory: Path) -> Path | None:
    """The newest result or receipt nested under one attempt directory."""
    if not directory.is_dir():
        return None
    newest = _newest(sorted(directory.glob(f"**/{RESULT_GLOB}")))
    if newest is not None:
        return newest
    for name in (ATTEMPT_NAME, RECEIPT_NAME):
        named = directory / name
        if named.is_file():
            return named
    return None


#: A settled run's local attempt directory is removed, so only a task ID read
#: back through a reachable Runtime can still inspect it.
_SETTLED_RUN_HINT = ("; settled runs remove local attempt directories \u2014 pass a task ID "
                     "against a reachable Runtime to inspect a settled run")


def _located_from_path(path: Path, resolved_from: str) -> Located:
    path = Path(path)
    file = _pick_within(path) if path.is_dir() else path
    if file is None:
        raise InspectError(f"no result, attempt.json or failure receipt under {path}{_SETTLED_RUN_HINT}")
    return Located(path=file, resolved_from=resolved_from, payload=_read_json(file))


def _find_by_id(root: Path, target: str) -> Path | None:
    """The newest directory named ``target`` under the data root, or its failure receipt."""
    escaped = _glob_escape(target)
    directories = sorted(
        (path for path in root.glob(f"**/{escaped}") if path.is_dir()),
        key=lambda path: path.stat().st_mtime if path.exists() else 0.0,
    )
    for directory in reversed(directories):
        if _pick_within(directory) is not None:
            return directory
    receipt = root / "generation" / "failures" / target / RECEIPT_NAME
    if receipt.is_file():
        return receipt
    return None


def locate(target: str | None = None, *, root: Path | str | None = None) -> Located:
    """Resolve ``target`` to one evidence file, reusing the runtime data-root layout.

    An existing path never consults the runtime data root; only a task/attempt
    id and the newest-evidence default do.
    """
    if target:
        candidate = Path(target).expanduser()
        if candidate.exists():
            return _located_from_path(candidate, "path")
        data = data_root(root)
        found = _find_by_id(data, target)
        if found is None:
            raise InspectError(
                f"no generation result or failure receipt found for {target!r} under {data}"
            )
        return _located_from_path(found, "task")
    data = data_root(root)
    latest = _newest(sorted(data.glob(f"**/{RESULT_GLOB}")))
    if latest is None:
        latest = _newest(sorted(data.glob(f"**/{RECEIPT_NAME}")))
    if latest is None:
        raise InspectError(f"no generation result or failure receipt found under {data}")
    return _located_from_path(latest, "latest")


# ---------------------------------------------------------------------------
# Settled-run readback — through the Runtime client, never its storage files
# ---------------------------------------------------------------------------


def _task_resource(value: Any) -> Mapping[str, Any]:
    """The task resource, whether Runtime nested it under ``task`` or not."""
    mapping = _as_mapping(value)
    nested = mapping.get("task")
    return nested if isinstance(nested, Mapping) else mapping


def _manifest_object_id(task: Mapping[str, Any]) -> str | None:
    """The settled ``result_manifest`` object a task readback names, if any."""
    settled = _as_mapping(task.get("result"))
    candidates: list[Mapping[str, Any]] = []
    for container in (settled, task):
        for key in ("result_manifest", "manifest_ref"):
            candidate = container.get(key)
            if isinstance(candidate, Mapping):
                candidates.append(candidate)
    rows = settled.get("outputs")
    if not isinstance(rows, list):
        rows = task.get("outputs")
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, Mapping) and _str_or_none(row.get("output_port") or row.get("name")) == "result_manifest":
            candidates.append(row)
    for candidate in candidates:
        object_id = candidate.get("object_id") or candidate.get("digest")
        if isinstance(object_id, str) and object_id:
            return object_id
    return None


def _object_reader(client: Any):
    """The Runtime-owned object reader, behind the SDK's two composition layers."""
    remote = getattr(client, "_remote", client)
    transport = getattr(remote, "_transport", remote)
    reader = getattr(transport, "get_object", None)
    if not callable(reader):
        raise InspectError("the Runtime client exposes no managed-object reader")
    return reader


def _read_object(client: Any, object_id: str) -> dict[str, Any]:
    """Read one managed object's bytes through Runtime and parse its JSON object."""
    response = _object_reader(client)(object_id)
    if isinstance(response, (bytes, bytearray)):
        raw = bytes(response)
    else:
        raw = response.get("data") if isinstance(response, Mapping) else getattr(response, "data", None)
    if not isinstance(raw, (bytes, bytearray)):
        raise InspectError(f"Runtime returned no bytes for managed object {object_id!r}")
    try:
        payload = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InspectError(f"managed object {object_id!r} is not readable JSON ({type(exc).__name__})") from exc
    if not isinstance(payload, dict):
        raise InspectError(f"managed object {object_id!r} is not a JSON object")
    return payload


def _runtime_object_id(client: Any, task_id: str, task: Mapping[str, Any]) -> str | None:
    """The result manifest the task readback names, falling back to Runtime's own associations."""
    object_id = _manifest_object_id(task)
    if object_id is not None:
        return object_id
    listed = client.tasks.list_managed_outputs(task_id)
    if not getattr(listed, "ok", False):
        return None
    return _manifest_object_id({"result": {"outputs": listed.data}})


def runtime_located(task_id: str, *, client_factory: Any = None) -> Located:
    """The durable settled-result envelope of one task, read through the Runtime client.

    A settled run's attempt directory is removed, so the evidence that outlives
    it is the ``result_manifest`` object Runtime holds. It is read through the
    public client: never by opening ``realm.sqlite3`` or walking the CAS.
    """
    from astrid.sdk import AstridClient

    open_client = client_factory or (lambda **kwargs: AstridClient.open_from_launcher(**kwargs))
    with open_client(start_pack_host=False) as client:
        shown = client.tasks.show(task_id)
        if not getattr(shown, "ok", False):
            failure = getattr(shown, "error", None)
            raise InspectError(
                f"Runtime has no task {task_id!r}: {getattr(failure, 'message', None) or failure}"
            )
        object_id = _runtime_object_id(client, task_id, _task_resource(shown.data))
        if object_id is None:
            raise InspectError(f"task {task_id!r} settled without a result manifest to inspect")
        payload = _read_object(client, object_id)
    return Located(path=None, resolved_from="runtime", payload=payload,
                   source=f"runtime://{task_id}/result_manifest")


def runtime_fallback(target: str, *, client_factory: Any = None) -> Located:
    """Read one settled run through Runtime, or explain why neither source can answer."""
    try:
        return runtime_located(target, client_factory=client_factory)
    except InspectError as exc:
        raise InspectError(
            f"no local evidence for {target!r}: a settled run's attempt directory is removed, "
            f"and the Runtime readback also failed ({exc}). Runtime must be reachable to inspect "
            "a settled run."
        ) from exc
    except Exception as exc:  # noqa: BLE001 - an unreachable Runtime is guidance, not a traceback
        raise InspectError(
            f"no local evidence for {target!r}: a settled run's attempt directory is removed, "
            f"and the Runtime is unavailable ({type(exc).__name__}: {exc}). Runtime must be "
            "reachable to inspect a settled run."
        ) from exc


# ---------------------------------------------------------------------------
# Evidence extraction
# ---------------------------------------------------------------------------


def _unwrap(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """The managed result, whether carried at the top level or inside a host receipt."""
    embedded = payload.get("managed_generation_result")
    return embedded if isinstance(embedded, Mapping) else payload


def _producer(result: Mapping[str, Any]) -> Mapping[str, Any]:
    return _as_mapping(_dig(result, "evidence", "producer"))


def _looks_like_api_prompt(value: Any) -> bool:
    if not isinstance(value, Mapping) or not value:
        return False
    return all(
        isinstance(node, Mapping) and isinstance(node.get("class_type") or node.get("type"), str)
        for node in value.values()
    )


def _sibling_directories(path: Path | None) -> list[Path]:
    if path is None:  # a Runtime readback has no local custody root to scan
        return []
    directories = [path.parent]
    for extra in (path.parent / "outputs", path.parent / "logs"):
        if extra.is_dir():
            directories.append(extra)
    return directories


def _compiled_prompt(payload: Mapping[str, Any], path: Path | None) -> tuple[dict[str, Any] | None, str | None]:
    """The compiled API prompt and where it was found."""
    result = _unwrap(payload)
    for container in (result, payload):
        candidate = _dig(container, "evidence", "producer", "attempt", "record", "compiled_prompt")
        if _looks_like_api_prompt(candidate):
            return dict(candidate), "result"
    candidate = result.get("compiled_prompt")
    if _looks_like_api_prompt(candidate):
        return dict(candidate), "record"
    for directory in _sibling_directories(path):
        for sibling in sorted(directory.glob("evidence-source-*.json")):
            try:
                loaded = _read_json(sibling)
            except InspectError:
                continue
            if _looks_like_api_prompt(loaded):
                return loaded, str(sibling)
    if _looks_like_api_prompt(result):
        return dict(result), "payload"
    return None, None


def _identity(result: Mapping[str, Any]) -> tuple[str | None, str | None]:
    identity = _as_mapping(result.get("identity"))
    task = result.get("task_id") or identity.get("task_id")
    attempt = result.get("attempt_id") or identity.get("attempt_id")
    return _str_or_none(task), _str_or_none(attempt)


def _status(result: Mapping[str, Any]) -> str | None:
    for value in (
        _dig(result, "outcomes", "execution", "status"),
        result.get("outcome"),
        result.get("status"),
        result.get("stage"),
    ):
        text = _str_or_none(value)
        if text:
            return text
    return None


def _prompt_id(result: Mapping[str, Any]) -> str | None:
    for value in (
        _dig(result, "evidence", "producer", "prompt_history", "prompt_id"),
        _dig(result, "evidence", "producer", "metadata", "record", "prompt_id"),
        result.get("prompt_id"),
    ):
        text = _str_or_none(value)
        if text:
            return text
    return None


def _comfy_commit(result: Mapping[str, Any]) -> str | None:
    for value in (
        _dig(result, "evidence", "producer", "attempt", "record", "comfy_commit"),
        _dig(result, "evidence", "producer", "runtime", "comfy_commit"),
        result.get("comfy_commit"),
    ):
        text = _str_or_none(value)
        if text:
            return text
    return None


def _output_rows(result: Mapping[str, Any], *, verify: bool, evidence_path: Path | None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in result.get("outputs") or []:
        if not isinstance(row, Mapping):
            continue
        item = {key: row.get(key) for key in ("path", "bytes", "media_type", "sha256", "output_port")}
        if verify:
            item.update(_verify_artifact(row.get("path"), evidence_path))
        rows.append(item)
    return rows


def _verify_artifact(raw_path: Any, evidence_path: Path | None) -> dict[str, Any]:
    """Stat one delivered artifact relative to the result's custody root."""
    if evidence_path is None:
        # A Runtime readback has no local custody root, so presence is unknown
        # rather than absent: the durable manifest is the evidence.
        return {"present": None, "current_bytes": None, "resolved_path": None}
    bases = [evidence_path.parent.parent, evidence_path.parent, Path.cwd()]
    if isinstance(raw_path, str) and raw_path:
        for base in bases:
            candidate = base / raw_path
            try:
                if candidate.is_file():
                    return {"present": True, "current_bytes": candidate.stat().st_size,
                            "resolved_path": str(candidate)}
            except OSError:
                continue
    return {"present": False, "current_bytes": None, "resolved_path": None}


def _trace(payload: Mapping[str, Any], result: Mapping[str, Any]) -> dict[str, Any]:
    producer = _producer(result)
    prompt_history = _as_mapping(producer.get("prompt_history"))
    runtime = _as_mapping(producer.get("runtime"))
    record = _as_mapping(_as_mapping(producer.get("metadata")).get("record"))
    terminal = _as_mapping(runtime.get("terminal"))
    completion = (
        _str_or_none(_dig(result, "outcomes", "execution", "status"))
        or _str_or_none(terminal.get("completion_status"))
        or _str_or_none(record.get("completion_status"))
        or _status(result)
    )
    error = (
        runtime.get("error")
        or terminal.get("error")
        or record.get("error")
        or result.get("error")
        or payload.get("error")
    )
    if error is None and isinstance(result.get("cause"), Mapping):
        error = dict(result["cause"])
    node_errors = runtime.get("node_errors") or record.get("node_errors") or []
    if not isinstance(node_errors, list):
        node_errors = []
    return {
        "history_keys": sorted(str(key) for key in prompt_history),
        "completion_status": completion,
        "error": _json_safe(error),
        "node_errors": node_errors,
    }


# ---------------------------------------------------------------------------
# Graph analysis — the guides, samplers, models and their warnings
# ---------------------------------------------------------------------------


def _inputs(node: Mapping[str, Any]) -> Mapping[str, Any]:
    return _as_mapping(node.get("inputs"))


def _class_of(node: Mapping[str, Any]) -> str:
    value = node.get("class_type") or node.get("type")
    return value if isinstance(value, str) else ""


def _link_target(value: Any) -> str | None:
    """The upstream node id of an API link (``["12", 0]``), else ``None``."""
    if (isinstance(value, (list, tuple)) and len(value) == 2
            and isinstance(value[0], str) and isinstance(value[1], int)
            and not isinstance(value[1], bool)):
        return value[0]
    return None


def _first(inputs: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in inputs:
            return inputs[key]
    return None


def _is_guide(class_type: str) -> bool:
    lowered = class_type.lower()
    return any(marker in lowered for marker in _GUIDE_MARKERS)


def _is_sampler(class_type: str) -> bool:
    lowered = class_type.lower()
    return any(marker in lowered for marker in _SAMPLER_MARKERS)


def _is_model_loader(class_type: str) -> bool:
    lowered = class_type.lower()
    return any(marker in lowered for marker in _MODEL_LOADER_MARKERS)


def _consumers(nodes: Mapping[str, Mapping[str, Any]]) -> dict[str, set[str]]:
    """Downstream adjacency: node id -> the nodes that read its output."""
    graph: dict[str, set[str]] = {node_id: set() for node_id in nodes}
    for node_id, node in nodes.items():
        for value in _inputs(node).values():
            target = _link_target(value)
            if target in nodes:
                graph[target].add(node_id)
    return graph


def _path_to_sampler(
    start: str, nodes: Mapping[str, Mapping[str, Any]], consumers: Mapping[str, set[str]],
) -> list[str] | None:
    """The shortest downstream path from ``start`` to any sampler, inclusive."""
    if start not in nodes:
        return None
    if _is_sampler(_class_of(nodes[start])):
        return [start]
    seen = {start}
    parent: dict[str, str] = {}
    queue: deque[str] = deque([start])
    while queue:
        current = queue.popleft()
        for nxt in sorted(consumers.get(current, ())):
            if nxt in seen:
                continue
            seen.add(nxt)
            parent[nxt] = current
            if _is_sampler(_class_of(nodes[nxt])):
                path = [nxt]
                while path[-1] != start:
                    path.append(parent[path[-1]])
                return list(reversed(path))
            queue.append(nxt)
    return None


def _guide_source(inputs: Mapping[str, Any]) -> tuple[str | None, str | None]:
    for key in _GUIDE_SOURCE_KEYS:
        target = _link_target(inputs.get(key))
        if target is not None:
            return key, target
    for key, value in inputs.items():
        if key.startswith("ref_image"):
            target = _link_target(value)
            if target is not None:
                return key, target
    return None, None


def _guide_row(
    node_id: str, node: Mapping[str, Any],
    nodes: Mapping[str, Mapping[str, Any]], consumers: Mapping[str, set[str]],
) -> dict[str, Any]:
    inputs = _inputs(node)
    path = _path_to_sampler(node_id, nodes, consumers)
    source_input, source_node = _guide_source(inputs)
    return {
        "node_id": node_id,
        "class_type": _class_of(node),
        "strength": _first(inputs, _STRENGTH_KEYS),
        "start_percent": _first(inputs, _START_KEYS),
        "end_percent": _first(inputs, _END_KEYS),
        "source_input": source_input,
        "source_node": source_node,
        "reaches_sampler": bool(path),
        "path_to_sampler": path or [],
    }


def _sampler_row(node_id: str, node: Mapping[str, Any]) -> dict[str, Any]:
    inputs = _inputs(node)
    return {
        "node_id": node_id,
        "class_type": _class_of(node),
        "seed": inputs.get("seed"),
        "steps": inputs.get("steps"),
        "cfg": inputs.get("cfg"),
        "denoise": inputs.get("denoise"),
        "sampler_name": inputs.get("sampler_name"),
        "guider_from": _link_target(inputs.get("guider")),
        "latent_from": _link_target(inputs.get("latent_image") or inputs.get("latent")),
    }


def _model_row(node_id: str, node: Mapping[str, Any]) -> dict[str, Any]:
    inputs = _inputs(node)
    name = _first(inputs, _MODEL_NAME_KEYS)
    return {
        "node_id": node_id,
        "class_type": _class_of(node),
        "name": name if isinstance(name, str) else None,
    }


def analyze_graph(graph: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Every guide, sampler and model loader in one compiled API prompt."""
    nodes = {str(key): node for key, node in graph.items() if isinstance(node, Mapping)}
    consumers = _consumers(nodes)
    guides: list[dict[str, Any]] = []
    samplers: list[dict[str, Any]] = []
    models: list[dict[str, Any]] = []
    for node_id, node in nodes.items():
        class_type = _class_of(node)
        if _is_sampler(class_type):
            samplers.append(_sampler_row(node_id, node))
        if _is_model_loader(class_type):
            models.append(_model_row(node_id, node))
        if _is_guide(class_type):
            guides.append(_guide_row(node_id, node, nodes, consumers))
    return {"guides": guides, "samplers": samplers, "models": models}


def _h3_warnings(node_id: str, node: Mapping[str, Any]) -> list[str]:
    """A ``MiniMaxH3ReferenceToVideo`` that wires a reference image its prompt never binds."""
    if _class_of(node) != _H3_REFERENCE_CLASS:
        return []
    inputs = _inputs(node)
    wired = "ref_images.ref_image_0" in inputs
    if not wired and isinstance(inputs.get("ref_images"), Mapping):
        wired = inputs["ref_images"].get("ref_image_0") is not None
    if not wired:
        return []
    prompt = inputs.get("prompt")
    if isinstance(prompt, str) and _H3_BINDING_TOKEN not in prompt:
        return [
            f"h3_reference_unbound: node {node_id} ({_H3_REFERENCE_CLASS}) wires "
            f"ref_images.ref_image_0 but its prompt lacks '{_H3_BINDING_TOKEN}'"
        ]
    return []


def graph_warnings(graph: Mapping[str, Any] | None, analysis: Mapping[str, Any]) -> list[str]:
    """Every automatic warning the analysis can prove from the graph alone."""
    warnings: list[str] = []
    for row in analysis.get("guides", ()):
        if not row["reaches_sampler"]:
            warnings.append(
                f"guide_unreached: node {row['node_id']} ({row['class_type']}) "
                "does not reach any sampler"
            )
        strength = row["strength"]
        if isinstance(strength, (int, float)) and not isinstance(strength, bool) and strength == 0:
            warnings.append(
                f"guide_zero_strength: node {row['node_id']} ({row['class_type']}) has strength 0"
            )
    if graph is not None:
        for node_id, node in graph.items():
            if isinstance(node, Mapping):
                warnings.extend(_h3_warnings(str(node_id), node))
    return sorted(warnings)


def filter_nodes(graph: Mapping[str, Any], spec: str) -> list[dict[str, Any]]:
    """Nodes whose class contains any comma-separated token, or whose id is that token."""
    tokens = [token.strip() for token in str(spec).split(",") if token.strip()]
    rows: list[dict[str, Any]] = []
    for node_id, node in graph.items():
        if not isinstance(node, Mapping):
            continue
        class_type = _class_of(node)
        if any(token == node_id or token.lower() in class_type.lower() for token in tokens):
            rows.append({"node_id": str(node_id), "class_type": class_type,
                         "inputs": dict(_inputs(node))})
    return rows


def _is_task_id(target: str) -> bool:
    """A task/attempt id, as opposed to a path that simply has no evidence yet."""
    try:
        return not Path(target).expanduser().exists()
    except OSError:
        return True


def _locate_or_runtime(target: str | None, *, root: Path | str | None = None,
                       client_factory: Any = None) -> Located:
    """Local evidence first; a settled run the local attempt directory no longer holds falls back to Runtime."""
    try:
        return locate(target, root=root)
    except InspectError:
        if not target or not _is_task_id(target):
            raise
        return runtime_fallback(target, client_factory=client_factory)


# ---------------------------------------------------------------------------
# Public inspection entry point
# ---------------------------------------------------------------------------


def inspect_attempt(
    target: str | None = None, *, compiled_prompt: bool = False, nodes: str | None = None,
    trace: bool = False, outputs: bool = False, root: Path | str | None = None,
    client_factory: Any = None,
) -> dict[str, Any]:
    """Inspect one attempt's evidence, defaulting to a compact summary.

    ``warnings`` is always the first key so a reader sees the judgement before
    the detail. ``--nodes`` implies compiled-prompt mode but returns only the
    matching nodes instead of the whole (often 165 KB) graph. A settled run
    whose attempt directory is gone is read back through the Runtime client.
    """
    located = _locate_or_runtime(target, root=root, client_factory=client_factory)
    payload = located.payload
    result = _unwrap(payload)
    graph, graph_source = _compiled_prompt(payload, located.path)
    analysis = analyze_graph(graph) if graph is not None else {"guides": [], "samplers": [], "models": []}
    warnings = graph_warnings(graph, analysis)
    if graph is None:
        warnings = sorted([*warnings, "no_compiled_prompt: no compiled API prompt was found in this evidence"])
    task_id, attempt_id = _identity(result)
    envelope: dict[str, Any] = {
        "warnings": warnings,
        "ok": True,
        "schema": SCHEMA,
        "resolved_from": located.resolved_from,
        "source": located.source or str(located.path),
        "task_id": task_id,
        "attempt_id": attempt_id,
        "status": _status(result),
        "prompt_id": _prompt_id(result),
        "comfy_commit": _comfy_commit(result),
        "guides": analysis["guides"],
        "samplers": analysis["samplers"],
        "models": analysis["models"],
        "outputs": _output_rows(result, verify=outputs, evidence_path=located.path),
    }
    if graph_source is not None:
        envelope["compiled_prompt_source"] = graph_source
    if nodes is not None:
        envelope["nodes"] = filter_nodes(graph or {}, nodes)
    elif compiled_prompt:
        envelope["compiled_prompt"] = graph
    if trace:
        envelope["trace"] = _trace(payload, result)
    return envelope


def render_summary(payload: Mapping[str, Any]) -> str:
    """A compact human summary that never dumps the whole compiled prompt."""
    lines = [
        f"Inspect: {payload.get('source')} (resolved_from={payload.get('resolved_from')})",
        f"Task: {payload.get('task_id')}  attempt: {payload.get('attempt_id')}  "
        f"status: {payload.get('status')}",
        f"Prompt: {payload.get('prompt_id')}  comfy: {payload.get('comfy_commit')}",
    ]
    warnings = payload.get("warnings") or []
    lines.append(f"Warnings: {len(warnings)}")
    lines.extend(f"  ! {warning}" for warning in warnings)
    for label, rows in (("Guides", payload.get("guides")), ("Samplers", payload.get("samplers")),
                        ("Models", payload.get("models"))):
        rows = rows or []
        lines.append(f"{label} ({len(rows)}):")
        for row in rows:
            lines.append("  " + _row_line(row))
    lines.append(f"Outputs ({len(payload.get('outputs') or [])}):")
    for row in payload.get("outputs") or []:
        lines.append(f"  {row.get('output_port')}  {row.get('path')}  {row.get('bytes')} bytes")
    for node in payload.get("nodes") or []:
        lines.append(f"Node {node.get('node_id')} {node.get('class_type')}: {json.dumps(node.get('inputs'))}")
    trace = payload.get("trace")
    if isinstance(trace, Mapping):
        lines.append(f"Trace: status={trace.get('completion_status')} error={trace.get('error')}")
    return "\n".join(lines)


def _row_line(row: Mapping[str, Any]) -> str:
    if "reaches_sampler" in row:
        return (f"{row.get('node_id')} {row.get('class_type')} strength={row.get('strength')} "
                f"reaches_sampler={row.get('reaches_sampler')} path={row.get('path_to_sampler')}")
    if "seed" in row:
        return (f"{row.get('node_id')} {row.get('class_type')} seed={row.get('seed')} "
                f"steps={row.get('steps')} cfg={row.get('cfg')} denoise={row.get('denoise')}")
    return f"{row.get('node_id')} {row.get('class_type')} name={row.get('name')}"


# ---------------------------------------------------------------------------
# Canonical import of a raw ComfyUI API JSON file
# ---------------------------------------------------------------------------


def slug_for(text: str) -> str:
    """A clean workflow id derived from a filename stem."""
    slug = _SLUG.sub("-", str(text).casefold()).strip("-")
    return slug or "workflow"


def parse_add_spec(value: str) -> dict[str, Any]:
    """Parse one ``URL@40HEX[:ClassA,ClassB]`` declaration into an added node ref."""
    url, separator, reference = str(value).rpartition("@")
    if not separator:
        raise InspectError("expected 40-char git commit after @")
    commit, _, class_part = reference.partition(":")
    if not _FULL_COMMIT.fullmatch(commit):
        raise InspectError("expected 40-char git commit after @")
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise InspectError(f"--add requires an HTTPS repository URL: {url!r}")
    url = url.rstrip("/")
    slug = parsed.path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    if not slug:
        raise InspectError(f"--add repository URL must name a repository: {url!r}")
    spec: dict[str, Any] = {
        "slug": slug, "source": "git", "url": url, "commit": commit.lower(), "entry_add": True,
    }
    classes = [item.strip() for item in class_part.split(",") if item.strip()]
    if classes:
        spec["classes"] = classes
    return spec


def parse_add_specs(values: Iterable[str]) -> list[dict[str, Any]]:
    return [parse_add_spec(value) for value in values]


def _missing_classes(report: Mapping[str, Any]) -> list[str]:
    """The non-core classes the offline schema could not resolve."""
    found: set[str] = set()
    for diagnostic in report.get("diagnostics") or []:
        if not isinstance(diagnostic, Mapping):
            continue
        if diagnostic.get("code") in _MISSING_CLASS_CODES:
            class_type = diagnostic.get("class_type")
            if isinstance(class_type, str) and class_type:
                found.add(class_type)
    return sorted(found)


def _load_bundle(workflow_path: Path) -> Any:
    """Re-open the emitted canonical bundle, or ``None`` when it cannot be read."""
    try:
        from vibecomfy.security.provenance import Provenance
        from vibecomfy.workflow_bundle import load_bundle

        return load_bundle(workflow_path, trust=Provenance.USER_CONFIRMED)
    except Exception:  # noqa: BLE001 - an unreadable bundle is reported by the offline missing classes
        return None


def _public_inputs(bundle: Any) -> dict[str, Any]:
    """The declared public inputs of the emitted canonical bundle."""
    rows: dict[str, Any] = {}
    if bundle is None:
        return rows
    for name, item in bundle.workflow.inputs.items():
        rows[str(name)] = {
            "node_id": _str_or_none(getattr(item, "node_id", None)),
            "field": _str_or_none(getattr(item, "field", None)),
            "type": getattr(item, "type", None),
            "default": _json_safe(getattr(item, "default", None)),
            "required": bool(getattr(item, "required", False)),
        }
    return rows


def _recorded_pins(bundle: Any, refs: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The node repositories the emitted bundle actually records, as ``--add`` pinned them."""
    recorded: Iterable[Any] = ()
    if bundle is not None:
        requirements = getattr(bundle.workflow, "requirements", None)
        recorded = getattr(requirements, "custom_node_refs", ()) or ()
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for row in [*recorded, *refs]:
        data = row if isinstance(row, Mapping) else getattr(row, "__dict__", {})
        repo = _str_or_none(data.get("url") or data.get("repo"))
        commit = _str_or_none(data.get("commit"))
        if not repo or not commit:
            continue
        classes = [name for name in data.get("classes") or () if isinstance(name, str) and name]
        if (repo, commit) in seen:
            continue
        seen.add((repo, commit))
        rows.append({"repo": repo, "commit": commit, "classes": classes})
    return rows


def _recheck_argv(workflow_path: Path) -> list[str]:
    """The one read-only recheck of the emitted bundle: a dry run, never a submission."""
    return ["astrid", "generate", "workflow", str(workflow_path),
            "--placement", "modal", "--dry-run", "--json"]


def _next_step(workflow_path: Path, required: Sequence[str]) -> str:
    """The one sentence that turns a required-input refusal into a runnable command."""
    return ("Add each required input, then recheck: astrid generate workflow "
            + str(workflow_path) + " --placement modal "
            + " ".join(f"--input {name}=<path>" for name in required) + " --dry-run --json")


def import_workflow_file(
    file: str | Path, *, out: str | Path | None = None, workflow_id: str | None = None,
    add: Iterable[str] = (), replace: bool = False,
) -> dict[str, Any]:
    """Import raw ComfyUI API JSON into a canonical VibeComfy bundle.

    The heavy lifting is VibeComfy's shared ``import_workflow_bytes`` service;
    this adapter resolves the bundle location, refuses to clobber an existing
    ``workflow.py`` unless ``replace`` is set, and reports the recheck command.
    """
    path = Path(file).expanduser()
    if not path.is_file():
        raise InspectError(f"no such workflow file: {path}")
    source_bytes = path.read_bytes()
    resolved_id = workflow_id or slug_for(path.stem)
    refs = parse_add_specs(add)

    from vibecomfy.porting.import_service import import_workflow_bytes

    artifacts = import_workflow_bytes(
        source_bytes, workflow_id=resolved_id, infer_inputs=True, added_node_refs=refs,
    )
    missing = _missing_classes(artifacts.report)
    # A single unambiguous --add claims the classes the offline schema could not
    # resolve, so the emitted pin names what it provides instead of a bare repo.
    if len(refs) == 1 and "classes" not in refs[0] and missing:
        refs = [{**refs[0], "classes": missing}]
        artifacts = import_workflow_bytes(
            source_bytes, workflow_id=resolved_id, infer_inputs=True, added_node_refs=refs,
        )

    bundle_dir = Path(out).expanduser() if out is not None else Path("workflows") / resolved_id
    workflow_path = bundle_dir / "workflow.py"
    if workflow_path.exists() and not replace:
        raise InspectError(f"{workflow_path} already exists; pass --replace to overwrite it")
    bundle_dir.mkdir(parents=True, exist_ok=True)
    (bundle_dir / "source.json").write_bytes(artifacts.source_bytes)
    workflow_path.write_bytes(artifacts.python_bytes)
    (bundle_dir / "workflow.vibe.json").write_bytes(artifacts.companion_bytes)

    bundle = _load_bundle(workflow_path)
    inputs = _public_inputs(bundle)
    required = sorted(name for name, row in inputs.items() if row.get("required"))
    payload: dict[str, Any] = {
        "ok": True,
        "workflow_id": resolved_id,
        "bundle_dir": str(bundle_dir),
        "workflow_path": str(workflow_path),
        "inputs": inputs,
        "required_inputs": required,
        "pins_recorded": _recorded_pins(bundle, refs),
        # Re-read from the emitted bundle: a class the pinned --add now provides
        # is no longer missing, while run_readiness stays "not_assessed" because
        # a pinned source is a declaration, not an installation.
        "missing_classes": _emitted_missing_classes(bundle, artifacts.report),
        "readiness": artifacts.report.get("readiness"),
    }
    argv = _recheck_argv(workflow_path)
    if required:
        # The recheck cannot run without its inputs; offer the shape, never a
        # command that fails on arrival.
        payload["template_argv"] = argv
        payload["next_step"] = _next_step(workflow_path, required)
    else:
        payload["then_argv"] = argv
        if payload["missing_classes"] and not refs:
            # The bundle replay cannot resolve an unpinned class. Requirements
            # accepts the original JSON, never the generated Python bundle.
            # Do not silently drop any explicit --add mappings in a retry.
            payload["fixes"] = [{
                "id": "preview-missing-packs", "who": "agent", "scope": "read_only",
                "instruction": {
                    "step": ("Reconcile the unpinned classes by running requirements on the generated "
                             "source JSON before installing anything."),
                    "then_argv": ["astrid", "generate", "requirements",
                                  str(bundle_dir / "source.json"), "--placement", "modal", "--json"]},
            }]
    return payload


def _emitted_missing_classes(bundle: Any, report: Mapping[str, Any]) -> list[str]:
    """The classes still lacking a pin after ``--add`` declared what it provides."""
    if bundle is None:
        return _missing_classes(report)
    from astrid.core.generation.entries import _deferred_missing_node_classes

    return _deferred_missing_node_classes(bundle.workflow)


def render_import_summary(payload: Mapping[str, Any]) -> str:
    pins = payload.get("pins_recorded") or []
    lines = [
        f"Imported {payload.get('workflow_id')} -> {payload.get('bundle_dir')}",
        f"Workflow: {payload.get('workflow_path')}",
        f"Inputs: {', '.join((payload.get('inputs') or {}).keys()) or 'none'}",
        "Pinned: " + ("; ".join(_pin_line(pin) for pin in pins) or "none"),
        f"Missing classes: {', '.join(payload.get('missing_classes') or []) or 'none'}",
    ]
    if payload.get("template_argv"):
        lines.append("Required inputs: " + ", ".join(payload.get("required_inputs") or []))
        lines.append(payload.get("next_step") or "")
    else:
        lines.append("Recheck: " + " ".join(payload.get("then_argv") or []))
    return "\n".join(line for line in lines if line)


def _pin_line(pin: Mapping[str, Any]) -> str:
    classes = ", ".join(pin.get("classes") or []) or "declared classes"
    return f"{pin.get('repo')}@{pin.get('commit')} ({classes})"


__all__ = [
    "SCHEMA",
    "InspectError",
    "Located",
    "analyze_graph",
    "data_root",
    "filter_nodes",
    "graph_warnings",
    "import_workflow_file",
    "inspect_attempt",
    "locate",
    "parse_add_spec",
    "parse_add_specs",
    "render_import_summary",
    "render_summary",
    "runtime_fallback",
    "runtime_located",
    "slug_for",
]

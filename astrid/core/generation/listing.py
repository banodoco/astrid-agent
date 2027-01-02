"""Registry-backed generation inventory and conservative, read-only readiness."""
from __future__ import annotations

import argparse
import json
import urllib.parse
from typing import Any

from astrid.core.contracts.errors import AstridError
from astrid.core.generation.availability import (
    availability_declaration,
    availability_projection,
    model_availability,
    template_availability,
)
from astrid.core.generation.backends.comfy_target import (
    LOCAL_HTTP_SECONDS,
    MAX_JSON_BYTES,
    ComfyModelMissing,
    ComfyTarget,
    ComfyTargetClient,
    resolve_comfy_models,
)
from astrid.core.model_catalog.registry import ModelRegistry
from astrid.core.util.secrets import load_api_key
from astrid.packs.vibecomfy.direct_image.compiler import CANONICAL_CAPABILITIES
from astrid.sdk.invocation import discover


def catalog_rows() -> list[dict[str, Any]]:
    """Static inventory shared by the CLI and the generated capability index.

    The caller controls pack discovery scope; this function never probes a host
    or examines credentials. Backend membership is not a readiness claim.
    """
    rows: list[dict[str, Any]] = []
    def add(id: str, kind: str, mode: str = "", backend: str = "", template: str = "", source: str = "", availability: str = "available", reason: str = "") -> None:
        rows.append(dict(id=id, kind=kind, mode=mode, backend=backend, template=template,
                         source=source, availability=availability, reason=reason))

    declaration = availability_declaration()
    registry = ModelRegistry.load_default()
    for entry in registry.list_all(include_closed=True):
        for mode, spec in entry.modes.items():
            for backend, target in spec.backends.items():
                decision = model_availability(entry.id, mode, backend, declaration=declaration)
                unavailable = decision.get("available") is not True
                add(entry.id, entry.modality, mode, backend, target.template, "catalog",
                    "unavailable" if unavailable else "available",
                    decision.get("error", {}).get("message", "") if unavailable else "")
    for spec in CANONICAL_CAPABILITIES.values():
        if spec.model_id == "z-image-turbo":
            # Public direct-image spelling of the catalog's z-image identity.
            # Inventory follows G23's declaration, not the older leaf binding.
            _, mode = registry.get_by_mode("z-image", spec.mode)
            add(spec.model_id, "image", spec.mode, "local", mode.backends["local"].template, "catalog-alias")
            rows[-1]["registry_id"] = "z-image"
        else:
            if any((row["id"], row["mode"], row["backend"], row["template"]) ==
                   (spec.model_id, spec.mode, "local", spec.template_id) for row in rows):
                continue
            add(spec.model_id, "image", spec.mode, "local", spec.template_id, "direct-image")
    actions = declaration.get("actions", {})
    discovery = discover()
    for capability in discovery.actions:
        if not capability.id.startswith("generation.") and capability.id not in actions:
            continue
        name = capability.id.lower()
        kind = "image" if "image" in name or "thumbnail" in name else "video" if "video" in name else "audio" if "audio" in name or "speech" in name else "generation"
        record = actions.get(capability.id, {})
        unavailable = capability.id in actions and record.get("available") is not True
        error = record.get("error", {})
        add(capability.id, kind, source="action", availability="unavailable" if unavailable else "available", reason=error.get("message", "") if unavailable else "")
    existing = {row["id"] for row in rows if row["source"] == "action"}
    for action, record in actions.items():
        if action not in existing:
            add(action, "image" if "thumbnail" in action or "sampler" in action else "generation", source="action", availability="unavailable" if record.get("available") is not True else "available", reason=record.get("error", {}).get("message", ""))
    for route, fixture in declaration.get("fixture_only_routes", {}).items():
        if fixture:
            add(route, "fixture", source="fixture", availability="fixture-only", reason="fixture-only route")
    from astrid.core.generation.entries import action_entries, ready_entries, user_entries
    for entry in action_entries(discovery):
        for mode in entry["modes"]:
            record = actions.get(entry["action"], {})
            unavailable = entry["action"] in actions and record.get("available") is not True
            add(entry["id"], entry["kind"], mode, "action", entry["action"], "action-entry",
                "unavailable" if unavailable else "available",
                record.get("error", {}).get("message", "") if unavailable else "")
            rows[-1]["requirements"] = entry["requirements"]
            rows[-1]["isolation_requirements"] = entry["isolation_requirements"]
    for entry in user_entries():
        for mode in entry["modes"] or [""]:
            ambiguity = next((need["ambiguity"] for need in entry["needs"] if need.get("ambiguity")), "")
            add(entry["id"], entry["kind"], mode, "local", entry["bundle"], "user-entry",
                reason="entry mode requires review" if not mode else ambiguity)
    for entry in ready_entries():
        for mode in entry["modes"] or [""]:
            add(entry["id"], entry["kind"] or "generation", mode, "local", entry["bundle"], "ready-template",
                reason=entry["ambiguity"] or next((need["ambiguity"] for need in entry["needs"] if need.get("ambiguity")), ""))
            if entry.get("license_notice"):
                rows[-1]["license_notice"] = entry["license_notice"]
            if entry.get("registry_id"):
                rows[-1]["registry_id"] = entry["registry_id"]
            decision = template_availability(entry["id"], mode, "local", declaration=declaration)
            if entry.get("registry_id") and decision.get("available") is True:
                decision = model_availability(entry["registry_id"], mode, "local", declaration=declaration)
            if decision.get("available") is not True:
                rows[-1]["availability"] = "unavailable"
                rows[-1]["reason"] = decision.get("error", {}).get("message", "")
    from astrid.core.generation.entries import _EntryDiscovery, grouped_entries
    grouped_discovery = _EntryDiscovery()
    for entry in grouped_entries():
        for mode in entry["modes"]:
            add(entry["id"], entry["kind"], mode, "grouped", entry["contribution"], "grouped-entry")
            rows[-1].update(_grouped_row(entry, mode, grouped_discovery))
    for row in rows:
        record = None
        if row['source'] in {'catalog', 'catalog-alias', 'direct-image'}:
            record = model_availability(row.get('registry_id', row['id']), row['mode'], row['backend'], declaration=declaration)
        elif row['source'] in {'action', 'action-entry'}:
            record = actions.get(row['id'] if row['source'] == 'action' else row['template'])
        elif row['source'] == 'ready-template':
            record = template_availability(row['id'], row['mode'], row['backend'], declaration=declaration)
            if record.get('available') is True and row.get('registry_id'):
                record = model_availability(row['registry_id'], row['mode'], row['backend'], declaration=declaration)
        if record is not None and record.get('available') is not True:
            row.update(availability_projection(record))
    return sorted(rows, key=lambda row: (row["id"], row["kind"], row["mode"], row["backend"], row["source"], row["template"]))


def operation_backend(execution: str, *, backends: Any = None) -> dict[str, Any]:
    """The managed-operation policy one selected backend declares.

    ``execution`` names a backend id, and only a backend that runs one
    advertised provider operation carries a policy. A local or otherwise
    unmanaged selection is refused here with the managed ids that exist, so the
    preview never invents a provider for work that has none.
    """
    from astrid.core.contracts.errors import AstridError
    from astrid.core.generation.backends.registry import load_default_generation_backend_registry

    backends = backends if backends is not None else load_default_generation_backend_registry()
    managed_ids = [item.backend_id for item in backends.descriptors() if item.operations is not None]
    try:
        descriptor = backends.get_descriptor(execution)
    except KeyError as exc:
        raise AstridError(
            str(exc), code="unknown_generation_backend", field="execution",
            valid_options=sorted(item.backend_id for item in backends.descriptors()),
        ) from exc
    if descriptor.operations is None:
        raise AstridError(
            f"generation backend {execution!r} is not a managed provider operation",
            code="not_a_managed_operation", field="execution", valid_options=sorted(managed_ids),
            fix="Select a managed backend, or drop the explicit execution and let the catalog decide.",
        )
    return {
        "execution": descriptor.backend_id,
        "provider": descriptor.operations.provider,
        "credential": descriptor.operations.credential,
        "destinations": list(descriptor.operations.destinations),
    }


def compatible_operations(execution: str, *, modality: str | None = None,
                          registry: ModelRegistry | None = None,
                          backends: Any = None) -> list[dict[str, Any]]:
    """Every operation the selected backend serves, each bound to its own provider.

    Only the catalog cells that declare *execution* are returned, and each one
    carries the credential and the submit, poll and media destinations that
    backend binds. A cell another backend serves is never included, so a
    preview built from this list can only ever show compatible operations.
    """
    binding = operation_backend(execution, backends=backends)
    registry = registry if registry is not None else ModelRegistry.load_default()
    return [
        {**binding, **operation}
        for operation in registry.operations_for(execution, modality=modality)
    ]


def managed_operation(execution: str, *, model: str, mode: str, modality: str | None = None,
                      registry: ModelRegistry | None = None, backends: Any = None) -> dict[str, Any]:
    """One selected managed operation: its bound provider, credential and destinations.

    A managed API accepts its own declared operations, so a request for a slot
    the selected backend does not serve is refused here, before any contact,
    naming the operations it does serve. ``digest`` identifies exactly this
    binding, so a later submission can prove the model, endpoint or routes have
    not changed since the preview.
    """
    import hashlib
    import json as json_module

    from astrid.core.contracts.errors import AstridError

    operations = compatible_operations(execution, modality=modality, registry=registry, backends=backends)
    cell = next((item for item in operations if item["model"] == model and item["mode"] == mode), None)
    if cell is None:
        supported = sorted(f"{item['model']}@{item['mode']}" for item in operations)
        raise AstridError(
            f"{execution} serves no operation {model!r} mode {mode!r}",
            code="managed_operation_unsupported", field="execution", valid_options=supported,
            fix=(f"Select one of the declared {execution} operations: " + ", ".join(supported) + ".")
            if supported else f"{execution} declares no operation for this request.",
        )
    identity = {key: cell[key] for key in
                ("execution", "provider", "credential", "destinations", "model", "mode", "endpoint")}
    return {**cell, "digest": "sha256:" + hashlib.sha256(
        json_module.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()}


def _grouped_row(entry: dict[str, Any], mode: str, discovery: Any) -> dict[str, Any]:
    """What ``generate list`` shows for one mode of a grouped tool: its owner and the implementation it selects.

    This is the selection an explicit request for the tool makes, from the same function the dry run
    and the submission use. When none can be made, the row names the choices or the reason instead.
    """
    from astrid.core.contracts.errors import AstridError
    from astrid.core.generation.entries import build_selection, resolve_grouped_entry

    row: dict[str, Any] = {"pack": entry["pack"], "selection": None}
    try:
        resolved = resolve_grouped_entry(entry["id"], mode=mode, pack=entry["pack"], _discovery=discovery)
    except ValueError as exc:
        return {**row, "availability": "unavailable", "reason": str(exc)}
    row["implementations"] = [{key: item[key] for key in ("id", "entry", "engine", "availability")}
                              for item in resolved["implementations"]]
    try:
        selection = build_selection(entry, mode=mode, _discovery=discovery, _resolved=resolved)
    except AstridError as exc:
        return {**row, "reason": exc.cause, "fix": exc.fix, "choices": list(exc.valid_options)}
    for item in row["implementations"]:
        item["selected"] = item["id"] == selection["implementation"]
    return {**row, "selection": selection,
            "reason": f"selects {selection['tool']}@{selection['implementation']} "
                      f"({selection['entry']}, {selection['engine']})"}


def runtime_placement_endpoint(client: Any = None) -> str | None:
    """The attached ComfyUI endpoint that the Runtime placement default names, if it names one."""
    from astrid.core.generation import settings
    from astrid.core.generation.targets import normalize_target

    default = settings.placement_default(client)
    if default.get("kind") != "attached" or not default.get("endpoint"):
        return None
    return normalize_target({"endpoint": default["endpoint"]}).endpoint


def target_selection(client: Any = None, request: str = "auto", repo: Any = None):
    """``resolve_target``, where the Runtime placement default outranks a TOML target and discovery.

    An environment override and an explicit request still win, as they do in ``resolve_target``.
    """
    from astrid.core.generation import targets

    return targets.resolve_target(request, repo=repo,
                                  settings_endpoint=lambda: runtime_placement_endpoint(client))


def placement_block(selection: Any) -> dict[str, Any]:
    """The resolved placement of a target selection and where it came from."""
    endpoint = selection.record.endpoint if selection.record is not None else None
    return {"resolved": {"kind": "attached" if endpoint else "managed", "endpoint": endpoint},
            "source": selection.source}


def _targets() -> list[tuple[ComfyTarget, dict[str, Any] | None]]:
    from astrid.packs.vibecomfy.local import scan
    ports = [8188, 8000]
    endpoint = runtime_placement_endpoint()
    if endpoint is not None:
        ports.append(urllib.parse.urlsplit(endpoint).port)
    targets = {}
    for server in scan(list(dict.fromkeys(ports))).get("servers", []):
        try:
            target = ComfyTarget(server["url"], "attached", facts=server)
        except (KeyError, TypeError, ValueError):
            continue
        if target.url in targets:
            continue
        try:
            # Full schema generation can be slow; use the client's existing bounded
            # object_info deadline rather than treating a slow inventory as absent.
            schema = ComfyTargetClient(target).request_json(
                "/object_info", timeout=LOCAL_HTTP_SECONDS, response_limit=MAX_JSON_BYTES,
            )
            if not isinstance(schema, dict):
                schema = None
        except Exception:  # Untrusted endpoint failures are data, never diagnostics.
            schema = None
        targets[target.url] = (target, schema)
    return [targets[url] for url in sorted(targets)]


class _InventoryClient(ComfyTargetClient):
    """Resolve every row against one bounded, read-only target capture."""

    def __init__(self, target: ComfyTarget, schema: dict[str, Any]):
        super().__init__(target)
        self._inventory = schema

    def object_info(self) -> dict[str, Any]:
        return self._inventory


def _readiness_fix(exc: BaseException, fallback: str) -> str:
    """The refusal's own install guidance, when it carries readiness issues.

    Attached refusals already name the pack and commands for a missing node,
    or the file and folder for a missing model; the listing row must not
    flatten that to generic advice.
    """
    readiness = getattr(exc, "readiness", None)
    if isinstance(readiness, dict):
        messages = [issue["message"] for issue in readiness.get("issues", [])
                    if isinstance(issue, dict) and issue.get("message")]
        if messages:
            return " ".join(messages)
    return fallback


def _local_readiness(row: dict[str, Any], registry: ModelRegistry,
                     target: ComfyTarget | None, schema: dict[str, Any] | None,
                     client: _InventoryClient | None = None) -> dict[str, Any]:
    result = {"target": target.url if target else "attached", "target_kind": "attached",
              "ready": False, "readiness_scope": "target_inventory", "models_present": []}
    if row["source"] in {"user-entry", "ready-template"} and row.get("reason"):
        return {**result, "reason": row["reason"], "fix": "Review the entry's kind, mode, and requirements."}
    if target is None or schema is None:
        return {**result, "reason": "no attached ComfyUI target or model probe unavailable",
                "fix": "Start ComfyUI on loopback and make /object_info available."}
    client = client if client is not None else _InventoryClient(target, schema)
    if row["source"] in {"user-entry", "ready-template"}:
        from tempfile import TemporaryDirectory

        from astrid.core.generation import entries
        from astrid.packs.vibecomfy.production_engine import (
            ProductionEngineError,
            load_workflow_path,
        )

        if row["source"] == "ready-template" and row.get("registry_id"):
            try:
                plan = resolve_comfy_models(client, registry, row["registry_id"], row["mode"])
            except (ComfyModelMissing, KeyError, ValueError) as exc:
                return {**result, "reason": "required models missing or ambiguous",
                        "fix": _readiness_fix(
                            exc, "Provide the catalog-declared model roles on the attached ComfyUI.")}
            return {**result, "ready": True, "reason": "required model roles present (model bytes unverified)",
                    "fix": "", "models_present": sorted(plan["roles"].values()),
                    "model_roles": plan["roles"], "model_bytes": plan["model_bytes"]}
        candidates = entries.user_entries() if row["source"] == "user-entry" else entries.ready_entries()
        entry = next((item for item in candidates if item["id"] == row["id"]), None)
        if entry is None:
            return {**result, "reason": "workflow entry unavailable", "fix": "Import the entry again."}
        try:
            with TemporaryDirectory(prefix="astrid-entry-list-") as scratch:
                loaded = load_workflow_path(entries.bundle_path(entry), scratch, comfy_url=target.url)
                entries.target_schema(entry, loaded.resolved.workflow, client)
        except (OSError, ValueError, KeyError, ProductionEngineError) as exc:
            return {**result, "reason": str(exc), "fix": _readiness_fix(
                exc, "Provide the workflow's required nodes and models on the attached ComfyUI.")}
        return {**result, "ready": True, "reason": "workflow nodes and model references present (model bytes unverified)",
                "fix": "", "models_present": sorted({need["value"] for need in entry["needs"] if need.get("value")}),
                "model_bytes": "unverified_target_inventory"}
    try:
        model_id = row.get("registry_id", row["id"])
        _, mode = registry.get_by_mode(model_id, row["mode"])
        spec = mode.backends.get("local")
        if not spec or not spec.model_roles or spec.template != row["template"]:
            raise KeyError("no matching catalog role declaration")
    except KeyError:
        return {**result, "reason": "model requirements unavailable in catalog",
                "fix": "Inspect the workflow; add exact loader roles to its model catalog declaration."}
    try:
        plan = resolve_comfy_models(client, registry, model_id, row["mode"])
    except ComfyModelMissing as exc:
        roles = sorted(exc.failures)
        requirements = [f"{role} ({' or '.join(spec.model_roles[role].names)})" for role in roles]
        return {**result, "reason": "required models missing or ambiguous", "missing_roles": roles,
                "fix": _readiness_fix(exc, "Provide exactly one declared choice per role in the "
                    "attached ComfyUI: " + "; ".join(requirements) + ".")}
    except Exception:  # Do not expose endpoint or resolver exception contents.
        return {**result, "reason": "target model probe unavailable",
                "fix": "Check the attached ComfyUI /object_info model inventory."}
    return {**result, "ready": True, "reason": "required model roles present (model bytes unverified)",
            "fix": "", "models_present": sorted(plan["roles"].values()),
            "model_roles": plan["roles"], "model_bytes": plan["model_bytes"]}


def _key_present(name: str, cache: dict[str, bool]) -> bool:
    """Whether Astrid's canonical credential policy resolves *name*.

    Readiness follows the same policy the call itself uses — explicit value,
    shared ``astrid.env``, process environment — so a key stored only in the
    shared file is not reported missing. Only presence is observed: no
    resolved value is returned, printed or logged. Each distinct name is
    resolved once per listing.
    """
    if name not in cache:
        try:
            load_api_key(name)
        except (AstridError, OSError):
            cache[name] = False
        else:
            cache[name] = True
    return cache[name]


def generation_rows(kind: str | None = None) -> list[dict[str, Any]]:
    rows = [row for row in catalog_rows() if kind is None or row["kind"] == kind]
    targets = _targets() if any(row["backend"] == "local" for row in rows) else []
    registry = ModelRegistry.load_default() if any(row["backend"] == "local" for row in rows) else None
    # One inventory client per target: its folder listing is then read once for all of that target's rows.
    shared = [(target, schema, _InventoryClient(target, schema) if target is not None and schema is not None else None)
              for target, schema in (targets or [(None, None)])]
    output = []
    keys: dict[str, bool] = {}
    for row in rows:
        base = dict(row)
        if row["availability"] != "available":
            output.append({**base, "target": "declaration", "ready": False, "reason": row["reason"], "fix": row.get("fix") or "Use an implemented generation route; see the availability declaration.", "models_present": []})
        elif row["source"] == "grouped-entry":
            selected = row["selection"] is not None
            output.append({**base, "target": "grouped", "ready": selected,
                           "readiness_scope": "implementation_selection",
                           "reason": row["reason"], "fix": "" if selected else (row.get("fix") or ""),
                           "models_present": []})
        elif row["source"] == "action-entry":
            output.append({**base, "target": "action", "ready": False,
                           "readiness_scope": "requirements_unverified",
                           "reason": "request-specific action requirements and tracked parent are not verified",
                           "fix": "Inspect the action requirements and use a tracked Runtime parent when available.",
                           "models_present": []})
        elif row["backend"] == "local":
            assert registry is not None
            for target, schema, client in shared:
                output.append({**base, **_local_readiness(row, registry, target, schema, client)})
        elif row["backend"] in {"cloud", "wavespeed"}:
            key_name = "FAL_KEY" if row["backend"] == "cloud" else "WAVESPEED_API_KEY"
            has_key = _key_present(key_name, keys)
            output.append({**base, "target": row["backend"], "ready": has_key, "readiness_scope": "key_presence", "reason": "key present" if has_key else "no key", "fix": "" if has_key else f"Store {key_name} in the shared astrid.env file (astrid credential set {key_name}) or provide it through the process environment.", "models_present": []})
        elif row["backend"] == "codex":
            from astrid.core.generation.backends.codex import codex_unavailable_reason
            reason = codex_unavailable_reason()
            output.append({**base, "target": "codex", "ready": reason is None, "readiness_scope": "installation_presence", "reason": reason or "binary and auth file present", "fix": "Install and sign in to Codex." if reason else "", "models_present": []})
        else:
            output.append({**base, "target": row["backend"] or "action", "ready": False, "reason": "readiness not established", "fix": "Inspect the capability's requirements before invocation.", "models_present": []})
    return sorted(output, key=lambda row: (row["id"], row["kind"], row["mode"], row["backend"], row["source"], row["target"], row["template"]))


def main(argv: list[str] | None = None) -> int:
    from astrid.core.generation.cli import subcommand_names
    if argv and (argv[0] in {"-h", "--help"} or (argv[0] != "list" and argv[0] in subcommand_names())):
        # The generation CLI owns every subcommand but `list`; its own parser
        # is the source of the set, not a list kept here.
        from astrid.core.generation.cli import main as workflow_main
        return workflow_main(argv)
    parser = argparse.ArgumentParser(prog="astrid generate", description="Discover generation capabilities and readiness.")
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="list generation capabilities")
    listing.add_argument("--kind", choices=("image", "video", "audio", "generation", "fixture"))
    listing.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    rows = generation_rows(args.kind)
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, sort_keys=True))
    else:
        for row in rows:
            status = row["reason"]
            if row["ready"] and row.get("readiness_scope") == "target_inventory":
                status = f"ready: {status}"
            fix = f"; fix: {row['fix']}" if row["fix"] else ""
            notice = f"; {row['license_notice']}" if row.get("license_notice") else ""
            print(f"{row['id']}  {row['kind']}  {row['mode'] or '-'}  {row['target']}  {status}{fix}{notice}")
    return 0

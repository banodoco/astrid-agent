"""Draft binding of admitted group providers to retained Runtime source custody.

This composes existing owners; it never creates a grant or activates provider
code. The caller must retain the context through archive creation/execution and
use the existing private Runtime descriptor at the worker boundary. Default
RunPod selection and provider-definition transport remain their owners' seams.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any

from astrid.core.extensions.model import Contribution
from astrid.core.extensions.registry import ExtensionRegistry, ExtensionUnavailable
from astrid.core.pack.source_setup import InstalledSource


@dataclass(frozen=True, kw_only=True)
class GroupProviderSource(InstalledSource):
    """An independently captured source, not a transferable execution grant.

    ``definitions_bytes`` is retained separately: the host's source capture
    deliberately omits .build, and pack-tree-v1 does not authenticate PIN.
    """

    installed_root: Path
    group_identity: Mapping[str, str | int]
    contribution_ids: tuple[str, ...]
    action_ids: tuple[str, ...]
    definitions_bytes: bytes


def _require_group_provider(
    registry: ExtensionRegistry, contribution: Contribution,
    expected: Mapping[str, Any], custody: Any,
) -> tuple[Path, dict[str, Any], dict[str, Any], bytes]:
    """Check expectations against both current admission and retained authority.

    The collection read lock belongs to the caller. A freshly computed source
    or manifest digest cannot replace the launcher's retained source grant.
    """
    from astrid.core.pack.canonical import reject_symlinked_path, validate_canonical_pack
    from astrid.core.pack.identity import pack_digest, read_pin
    from astrid.core.pack.transaction import read_group

    def refuse(message: str) -> None:
        raise ExtensionUnavailable(f"{contribution.id}: {message}", reason="custody",
                                   fix="resolve and admit the provider again through the Runtime owner")

    if not isinstance(expected, Mapping) or set(expected) != {"pack_id", "group_identity", "action_ids"}:
        refuse("provider expectation must contain the exact generic identity fields")
    identity = expected["group_identity"]
    if (expected["pack_id"] != contribution.pack or not isinstance(identity, Mapping)
            or set(identity) != {"sourceDigest", "definitionsDigest", "committedRevision"}
            or any(not isinstance(identity[key], str) or not re.fullmatch(r"[0-9a-f]{64}", identity[key])
                   for key in ("sourceDigest", "definitionsDigest"))
            or type(identity["committedRevision"]) is not int or identity["committedRevision"] < 1):
        refuse("provider group identity is invalid or mismatched")
    actions = expected["action_ids"]
    if (not isinstance(actions, (tuple, list))
            or any(not isinstance(action, str) for action in actions)
            or tuple(actions) != tuple(sorted(set(actions)))):
        refuse("provider action identities must be unique and ordered")
    # Take independent immutable values before invoking any other owner.
    expectation = {"pack_id": contribution.pack, "group_identity": dict(identity),
                   "action_ids": tuple(actions)}
    identity = expectation["group_identity"]
    registry._require_current(contribution)
    root = reject_symlinked_path(contribution.path.parents[2])
    group = read_group(root.parent)
    admission = group.admissions.get(contribution.pack)
    if (contribution.scope == "built-in" or group.paths.get(contribution.pack) != root
            or not group.transaction_id or not isinstance(admission, Mapping)
            or admission.get("packId") != contribution.pack
            or any(admission.get(key) != value for key, value in expectation["group_identity"].items())
            or type(admission.get("committedRevision")) is not int
            or admission["committedRevision"] > group.revision
            or not isinstance(admission.get("transactionId"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", admission["transactionId"])
            or (admission["committedRevision"] == group.revision
                and admission["transactionId"] != group.transaction_id)):
        refuse("provider has no matching current committed group admission")
    custody.verify()
    retained = custody.source_for(root)
    if retained is None or retained["root"] != str(root):
        refuse("provider has no exact retained Runtime source grant")
    pin_path = reject_symlinked_path(root / "PIN")
    definitions_path = reject_symlinked_path(root / ".build/definitions.json")
    pin_bytes = pin_path.read_bytes()
    definitions_bytes = definitions_path.read_bytes()
    pin = read_pin(pin_path)
    definitions = json.loads(definitions_bytes)
    subpath = definitions.get("subpath")
    if not isinstance(subpath, str) or not subpath:
        refuse("provider definitions have no source subpath")
    pinned_source = retained["repository"] + ("#" + subpath if subpath != "." else "")
    if (pack_digest(root) != identity["sourceDigest"]
            or pin["origin"] not in {"user", "default"}
            or pin["digest"] != identity["sourceDigest"]
            or pin["commit"] != retained["revision"] or pin["source"] != pinned_source
            or hashlib.sha256(definitions_bytes).hexdigest() != identity["definitionsDigest"]
            or definitions.get("source", {}).get("kind") != "git"
            or any(definitions.get(key) != retained[key] for key in ("repository", "revision", "tree"))
            or base64.b64decode(retained["contents"].get("PIN", ""), validate=True) != pin_bytes
            or base64.b64decode(retained["contents"].get(".build/definitions.json", ""),
                                validate=True) != definitions_bytes):
        refuse("provider source, PIN or definitions differ from admitted Runtime custody")
    pack = validate_canonical_pack(root, expected_pack_id=contribution.pack).definition
    if tuple(sorted(f"{pack.id}.{key}" for key in pack.actions)) != expectation["action_ids"]:
        refuse("provider actions differ from the admitted expectation")
    return root, expectation, pin, definitions_bytes


@contextmanager
def capture_group_providers(
    registry: ExtensionRegistry, expected: Mapping[str, Mapping[str, Any]], *, custody: Any,
) -> Iterator[tuple[GroupProviderSource, ...]]:
    """Capture selected current providers using the existing Runtime/pack owners.

    ``expected`` has P1-B's qualified-id mapping shape, but is only an
    expectation. An absent, unbound, changed or caller-made custody handle
    refuses before a byte snapshot is exposed. No new loader or grant path.
    """
    from astrid.core.execution import generic_host as host
    from astrid.core.pack.source_setup import _tree_digest
    from astrid.core.pack.transaction import group_read_lock

    if type(custody) is not host._RuntimeSourceCustody:
        raise ExtensionUnavailable("provider capture requires retained Runtime source custody",
                                   reason="custody", fix="use the Runtime owner's bound custody handle")
    if not isinstance(expected, Mapping) or any(not isinstance(key, str) for key in expected):
        raise ExtensionUnavailable("provider expectations must be a qualified-id mapping",
                                   reason="custody", fix="use the admitted provider expectations")
    custody.verify()
    registry.load()
    available = {c.id: c for point in registry.points() for c in registry.contributions(point.id)}
    missing = sorted(set(expected) - set(available))
    if missing:
        raise ExtensionUnavailable(f"provider absent from current admission: {', '.join(missing)}",
                                   reason="custody", fix="resolve and admit the provider again")
    contributions = tuple(available[key] for key in sorted(expected))
    with ExitStack() as stack:
        for collection in sorted({c.path.parents[3] for c in contributions}):
            stack.enter_context(group_read_lock(collection))
        checked: dict[str, tuple[Path, dict[str, Any], dict[str, Any], bytes]] = {}
        identifiers: dict[str, list[str]] = {}
        for contribution in contributions:
            value = _require_group_provider(registry, contribution, expected[contribution.id], custody)
            prior = checked.setdefault(contribution.pack, value)
            if prior != value:
                raise ExtensionUnavailable(f"{contribution.id}: conflicting provider identities in one pack",
                                           reason="custody", fix="admit the provider set together again")
            identifiers.setdefault(contribution.pack, []).append(contribution.id)
        result = []
        for pack_id, (root, expectation, pin, definitions_bytes) in sorted(checked.items()):
            record = SimpleNamespace(definition=SimpleNamespace(metadata={
                "source_pack": pack_id, "pack_root": str(root)}))
            generation = host._selected_pack_generation(record)
            captured = stack.enter_context(host._portable_pack_capture(
                generation, expected_digest=expectation["group_identity"]["sourceDigest"]))
            snapshot = captured[2]
            retained = custody.source_for(root)
            if (retained is None or (snapshot / "PIN").read_bytes()
                    != base64.b64decode(retained["contents"]["PIN"], validate=True)):
                raise ExtensionUnavailable(f"{pack_id}: captured PIN differs from Runtime custody",
                                           reason="custody", fix="admit the provider again")
            result.append(GroupProviderSource(
                pack_id=pack_id, pack_root=snapshot, repository=pin["source"], revision=pin["commit"],
                pack_subpath=json.loads(definitions_bytes)["subpath"],
                manifest_sha256=hashlib.sha256((snapshot / "pack.yaml").read_bytes()).hexdigest(),
                tree_sha256=_tree_digest(snapshot), source_kind="group", installed_root=root,
                group_identity=MappingProxyType(expectation["group_identity"]),
                contribution_ids=tuple(identifiers[pack_id]), action_ids=expectation["action_ids"],
                definitions_bytes=definitions_bytes))
        # Verify again after acquisition; no source/receipt publication precedes it.
        custody.verify()
        for contribution in contributions:
            _require_group_provider(registry, contribution, checked[contribution.pack][1], custody)
        yield tuple(result)
        custody.verify()
        for contribution in contributions:
            _require_group_provider(registry, contribution, checked[contribution.pack][1], custody)

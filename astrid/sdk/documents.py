"""Runtime document families and detached, conflict-safe working copies.

Markdown documents have string content; all other JSON values are lossless.
An adjacent ``.astrid.json`` file binds edits to the original runtime identity.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any, Mapping

from runtime_protocol import platform

from .contracts import DomainResult, ErrorObject
from .media_transcript import transcript_document_id
from .pagination import page_pair
from .remote import _RemoteFamily


def stable_document_id(project_id: str, kind: str, name: str = "default") -> str:
    """Stable one-per-project pack document ID; pass an explicit canonical ID."""
    if any(not isinstance(v, str) or not v.strip() for v in (project_id, kind, name)):
        raise ValueError("project_id, kind and name must be nonempty strings")
    return "document:" + str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([project_id, kind, name])))


RECAST_CHECKLIST_KIND = "h3_av.recast-checklist"

# The kinds Astrid itself writes, each named by its owning module. None of them is a
# pack declaration, so they never enter the pack lookup: a pack may be called "media",
# "h3_av" or "astrid" (its kind's first segment), and a broken one must not be able to
# refuse, or hijack the schema of, Astrid's own writes.
ASTRID_DOCUMENT_KINDS = frozenset({
    "media.transcript",      # astrid/sdk/media_transcript.py, astrid/sdk/whisper_transcript.py
    RECAST_CHECKLIST_KIND,   # this module
    "astrid.project-pack",   # astrid/core/element/project_packs.py
    "astrid.preferences",    # this module: the Preferences family
})


def recast_checklist_document_id(project_id: str, timeline: str, scene: str) -> str:
    """Stable ID for one scene's recast checklist in one project and timeline."""
    if any(not isinstance(v, str) or not v.strip() for v in (timeline, scene)):
        raise ValueError("timeline and scene must be nonempty strings")
    name = timeline.strip().casefold() + "\n" + scene.strip().casefold()
    return stable_document_id(project_id, RECAST_CHECKLIST_KIND, name)


def _recast_checklist_identity(content: str) -> tuple[str, str] | None:
    """(timeline, scene) from the checklist header table, or None if unfilled."""
    rows = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        rows.append([cell.strip() for cell in stripped.strip("|").split("|")])
    for index, cells in enumerate(rows):
        lowered = [cell.casefold() for cell in cells]
        if not cells or lowered[0] != "scene" or "timeline" not in lowered:
            continue
        timeline_column = lowered.index("timeline")
        for data in rows[index + 1:]:
            if data and all(cell and set(cell) <= set("-:") for cell in data):
                continue
            if len(data) > timeline_column and data[0] and data[timeline_column]:
                return data[timeline_column], data[0]
            return None
        return None
    return None


def _failure(code: str, message: str, **details: Any) -> DomainResult:
    return DomainResult.failure(ErrorObject(code, message, details))


# The Runtime code for a version that is not the current one, and the code this SDK
# already gives the same refusal when a checked-out base goes stale.
_VERSION_CONFLICT_CODES = frozenset({"conflict", "version_conflict"})


# A pack's own data carries its version in a content marker, ``<kind>/v<format_version>``.
_VERSIONED_KIND = re.compile(r"(?P<kind>.+)/v(?P<version>\d+)")


def _version_mismatch(kind: str, content: Any, declared: Any, path: str) -> str | None:
    """The pack's version and the document's, when the marker names *kind* at another one.

    ``documents.<format>.format_version`` in ``pack.yaml`` fixes the marker this kind
    writes, so a document carrying ``<kind>/v2`` while the pack reads ``1`` is read as
    the wrong constant. Name both versions instead: the author changed one of them.
    """
    marker = content.get(path) if isinstance(content, Mapping) and path and "." not in path else None
    match = _VERSIONED_KIND.fullmatch(marker) if isinstance(marker, str) else None
    if match is None or match["kind"] != kind or match["version"] == str(declared.format_version):
        return None
    return (
        f"pack {declared.pack.id!r} reads version {declared.format_version} of kind {kind!r} and this "
        f"document is version {match['version']} ({marker!r}); write the version the pack declares, "
        f"or declare format_version: {match['version']} and reinstall the pack"
    )


def _content_refusal(kind: str, content: Any) -> DomainResult | None:
    """Refuse *content* unless the pack that declares *kind* accepts it.

    ``None`` means the write may proceed: Astrid's own kind, no pack declaring the
    kind (leaving it exactly as it was), or a declaring pack's schema that accepts the
    content. A declaration that cannot produce exactly one usable schema refuses the
    write rather than letting unchecked data land.
    """
    from astrid.core.pack import PackValidationError
    from astrid.core.pack.document_kinds import DocumentKindError, find_document_kind
    from astrid.core.pack.document_schema import content_problem, schema_problem

    if kind in ASTRID_DOCUMENT_KINDS:
        return None
    try:
        declared = find_document_kind(kind)
    except (DocumentKindError, PackValidationError) as exc:
        return _failure("validation_error", str(exc), document_kind=kind)
    if declared is None:
        return None
    details = {"document_kind": kind, "pack": declared.pack.id}
    unsupported = schema_problem(declared.schema)
    if unsupported is not None:
        return _failure(
            "validation_error",
            f"pack {declared.pack.id!r} declares kind {kind!r} with a schema outside the "
            f"supported draft-07 subset at {unsupported.display_path}: {unsupported.expected}",
            **details,
        )
    problem = content_problem(declared.schema, content)
    if problem is None:
        return None
    mismatch = _version_mismatch(kind, content, declared, problem.path)
    if mismatch is not None:
        # Keep the ordinary clause: the wrong constant is still the field the schema refused.
        return _failure(
            "validation_error", f"{mismatch}, at {problem.display_path}: {problem.expected}",
            **details, path=problem.display_path,
        )
    return _failure(
        "validation_error",
        f"content for kind {kind!r} does not match the schema pack {declared.pack.id!r} "
        f"declares, at {problem.display_path}: {problem.expected}",
        **details,
        path=problem.display_path,
    )


def _split_windows_command_line(command: str) -> list[str]:
    """Split an EDITOR command using the Microsoft C runtime quote rules."""
    args: list[str] = []
    i = 0
    length = len(command)

    # argv[0] is a pathname: quotes group spaces, and backslashes are literal.
    while i < length and command[i] in " \t":
        i += 1
    if i == length:
        return args
    executable: list[str] = []
    quoted = False
    while i < length:
        char = command[i]
        if char == '"':
            quoted = not quoted
        elif char in " \t" and not quoted:
            break
        else:
            executable.append(char)
        i += 1
    args.append("".join(executable))

    # Remaining arguments use backslash parity to distinguish escaped quotes.
    while i < length:
        while i < length and command[i] in " \t":
            i += 1
        if i == length:
            break
        value: list[str] = []
        quoted = False
        while i < length:
            if command[i] in " \t" and not quoted:
                break
            slashes = 0
            while i < length and command[i] == "\\":
                slashes += 1
                i += 1
            if i < length and command[i] == '"':
                value.extend("\\" * (slashes // 2))
                if slashes % 2:
                    value.append('"')
                    i += 1
                elif quoted and i + 1 < length and command[i + 1] == '"':
                    value.append('"')
                    i += 2
                else:
                    quoted = not quoted
                    i += 1
            else:
                value.extend("\\" * slashes)
                if i < length and not (command[i] in " \t" and not quoted):
                    value.append(command[i])
                    i += 1
        args.append("".join(value))
    return args


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _binding(meta: Mapping) -> str:
    return _digest({field: meta[field] for field in ("endpoint", "realm_id", "actor_id", "scope", "project_id", "document_id", "kind", "format", "checkout_id")})


def _checkin_key(checkout_id: str, body_digest: str, base_version: int, *, legacy: bool = False) -> str:
    prefix = "document-checkin:" if legacy else "document-checkin-"
    return prefix + _digest([checkout_id, body_digest, base_version])


def _sidecar(path: Path) -> Path:
    return path.with_name(path.name + ".astrid.json")


def _write_metadata(path: Path, value: Mapping) -> None:
    fd, raw = tempfile.mkstemp(prefix=".astrid-document-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        platform.durable_replace(raw, path)
    finally:
        if os.path.exists(raw):
            os.unlink(raw)


class _DocumentFamily(_RemoteFamily):
    def _project(self, project: str | None) -> DomainResult:
        result = self._typed("get_project", project) if project else self._typed("current_project")
        if not result.ok:
            return result
        row = result.data if project else (result.data or {}).get("project")
        if not isinstance(row, Mapping):
            return _failure("not_found", "No project selected. Use astrid projects select <project>.")
        identity = row.get("project_id") or row.get("id")
        if not isinstance(identity, str) or not identity:
            return _failure("protocol_error", "Runtime did not return a canonical project identity.")
        return DomainResult.success(identity)

    def _identity(self) -> dict:
        handshake = self._client._last_handshake
        if not isinstance(handshake, Mapping):
            raise ValueError("An authenticated runtime handshake is required for document checkout.")
        result = {"endpoint": self._client.endpoint.rstrip("/"), "realm_id": handshake.get("realm_id"), "actor_id": handshake.get("actor_id")}
        if any(not isinstance(v, str) or not v for v in result.values()):
            raise ValueError("Runtime identity is incomplete.")
        return result

    def _checkout(self, row: Mapping, file: str | Path, *, scope: str, project_id: str | None, kind: str) -> DomainResult:
        path = Path(file).expanduser().absolute()
        metadata_path = _sidecar(path)
        try:
            if path.exists() or path.is_symlink() or metadata_path.exists() or metadata_path.is_symlink():
                raise FileExistsError("Checkout destination or sidecar already exists; choose a new --file path.")
            content = row["content"]
            format_ = "markdown" if isinstance(content, str) else "json"
            text = content if format_ == "markdown" else json.dumps(content, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
            metadata = {"schema": 1, **self._identity(), "scope": scope, "project_id": project_id, "document_id": row.get("document_id") or row.get("id"), "kind": kind, "format": format_, "base_version": row["version"], "base_digest": _digest(content), "checkout_id": uuid.uuid4().hex, "retry": None}
            metadata["binding_digest"] = _binding(metadata)
            if not isinstance(metadata["document_id"], str) or not metadata["document_id"]:
                raise ValueError("Runtime returned no document identity.")
            with path.open("x", encoding="utf-8", newline="") as handle:
                handle.write(text)
            # Reserve the second path exclusively as well. If metadata writing
            # fails, retain the working text and report it for recovery.
            with metadata_path.open("x", encoding="utf-8") as handle:
                json.dump(metadata, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            return DomainResult.success({"file": str(path), "metadata_file": str(metadata_path), "document_id": metadata["document_id"], "version": row["version"]})
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return _failure("checkout_failed", str(exc), file=str(path))

    def checkin(self, file: str | Path) -> DomainResult:
        path = Path(file).expanduser().absolute()
        try:
            metadata_path = _sidecar(path)
            if path.is_symlink() or metadata_path.is_symlink():
                raise ValueError("Working copy and metadata must be regular files, not symlinks.")
            meta = json.loads(metadata_path.read_text(encoding="utf-8"))
            required = {"schema", "endpoint", "realm_id", "actor_id", "scope", "project_id", "document_id", "kind", "format", "base_version", "base_digest", "checkout_id", "retry", "binding_digest"}
            if not isinstance(meta, dict) or set(meta) != required or isinstance(meta["schema"], bool) or meta["schema"] != 1:
                raise ValueError("Malformed checkout metadata; recover by checking out to a new path and copying your edits.")
            if meta["scope"] not in {"document", "user", "project"} or meta["format"] not in {"markdown", "json"}:
                raise ValueError("Invalid checkout scope or format.")
            if isinstance(meta["base_version"], bool) or not isinstance(meta["base_version"], int) or meta["base_version"] < 0:
                raise ValueError("Invalid checkout base version.")
            for field in ("document_id", "kind", "checkout_id", "base_digest"):
                if not isinstance(meta[field], str) or not meta[field]:
                    raise ValueError(f"Invalid checkout {field}.")
            if len(meta["base_digest"]) != 64 or any(c not in "0123456789abcdef" for c in meta["base_digest"]):
                raise ValueError("Invalid checkout base digest.")
            if meta["scope"] == "user":
                if meta["project_id"] is not None or meta["document_id"] != f"preferences:user:{meta['actor_id']}":
                    raise ValueError("User preference identity does not match its owner.")
            elif not isinstance(meta["project_id"], str) or not meta["project_id"]:
                raise ValueError("A pinned project identity is required.")
            if meta["scope"] == "project" and meta["document_id"] != f"preferences:project:{meta['project_id']}":
                raise ValueError("Project preference identity does not match its project.")
            if meta["scope"] != "document" and (meta["kind"] != "astrid.preferences" or meta["format"] != "markdown"):
                raise ValueError("Invalid preference kind or format.")
            if meta["binding_digest"] != _binding(meta):
                raise ValueError("Checkout identity metadata changed. Recover using a fresh checkout and copy your edits.")
            for field, value in self._identity().items():
                if meta[field] != value:
                    raise ValueError(f"Checkout {field} differs from the authenticated runtime; reconnect to its original realm and actor.")
            with path.open("r", encoding="utf-8", newline="") as handle:
                text = handle.read()
            content = text if meta["format"] == "markdown" else json.loads(text, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(f"Invalid JSON constant {value}")))
            body_digest = _digest(content)
            key = _checkin_key(meta["checkout_id"], body_digest, meta["base_version"])
            # A pending retry must go straight to the mutation so durable
            # server replay can succeed even though its base is now stale.
            retry = {"body_digest": body_digest, "base_version": meta["base_version"], "idempotency_key": key}
            if meta["retry"] is not None:
                pending = meta["retry"]
                if (not isinstance(pending, dict) or set(pending) != set(retry)
                        or pending["base_version"] != meta["base_version"]
                        or pending["idempotency_key"] not in {
                            _checkin_key(meta["checkout_id"], pending["body_digest"], pending["base_version"]),
                            _checkin_key(meta["checkout_id"], pending["body_digest"], pending["base_version"], legacy=True),
                        }):
                    raise ValueError("Malformed retry metadata.")
            if body_digest == meta["base_digest"] and meta["retry"] is None:
                remote = self._read_pinned(meta)
                if not remote.ok:
                    return self._preserve(remote, path)
                if remote.data["version"] != meta["base_version"]:
                    return _failure("version_conflict", "Remote document changed. Check out to a new path and reconcile your edits.", file=str(path), expected_version=meta["base_version"], actual_version=remote.data["version"])
                return DomainResult.success({"file": str(path), "changed": False, "version": meta["base_version"]})
            meta["retry"] = retry
            _write_metadata(metadata_path, meta)
            if meta["scope"] == "document":
                result = self._typed("update_document", meta["project_id"], meta["document_id"], content=content, expected_version=meta["base_version"], idempotency_key=key, key=key)
            else:
                result = self._typed("update_preferences", meta["scope"], content, project_id=meta["project_id"], expected_version=meta["base_version"], idempotency_key=key, key=key)
            if not result.ok:
                return self._preserve(result, path)
            meta.update(base_version=result.data["version"], base_digest=body_digest, retry=None)
            _write_metadata(metadata_path, meta)
            data = {"file": str(path), "changed": True, "document_id": meta["document_id"], "version": meta["base_version"]}
            if meta["scope"] == "project" and not content.strip():
                data["message"] = "Project overrides cleared; user preferences apply again."
            return DomainResult.success(data, receipt=result.receipt, idempotency_key=result.idempotency_key)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            return _failure("checkin_failed", str(exc), file=str(path))

    def _read_pinned(self, meta: dict) -> DomainResult:
        if meta["scope"] == "document":
            return self._typed("get_document", meta["project_id"], meta["document_id"])
        return self._typed("get_preferences", meta["scope"], project_id=meta["project_id"])

    @staticmethod
    def _preserve(result: DomainResult, path: Path) -> DomainResult:
        return DomainResult.failure(ErrorObject(result.error.code, result.error.message + " Your edited file is preserved; check out to a new path to reconcile changes.", {**result.error.details, "file": str(path)}), idempotency_key=result.idempotency_key)


class Documents(_DocumentFamily):
    def list(self, project: str | None = None, *, kind: str | None = None, limit: int = 50) -> DomainResult:
        resolved = self._project(project)
        if not resolved.ok:
            return resolved
        rows, seen, cursor = [], set(), None
        while True:
            result = self._typed("list_documents", resolved.data, cursor=cursor, limit=limit, kind=kind)
            if not result.ok:
                return result
            page = page_pair(result.data)
            if page is None:
                return _failure("protocol_error", "Runtime returned malformed document pagination.")
            items, next_cursor = page
            rows.extend(items)
            if next_cursor is None:
                return DomainResult.success(rows)
            if next_cursor in seen or next_cursor == cursor or len(seen) >= 10000:
                return _failure("protocol_error", "Runtime returned cyclic document pagination.")
            seen.add(next_cursor)
            cursor = next_cursor

    def show(self, document: str, *, project: str | None = None) -> DomainResult:
        resolved = self._project(project)
        return self._typed("get_document", resolved.data, document) if resolved.ok else resolved

    def create(self, *, kind: str, content: Any, project: str | None = None, document_id: str | None = None, idempotency_key: str | None = None) -> DomainResult:
        """Create one document, checked against the schema its kind's pack declares."""
        resolved = self._project(project)
        if not resolved.ok:
            return resolved
        refused = _content_refusal(kind, content)
        if refused is not None:
            return refused
        if kind == "media.transcript" and document_id is None:
            if not isinstance(content, Mapping) or not all(isinstance(content.get(name), str) and content[name]
                                                           for name in ("media_id", "source_id")):
                return _failure("validation_error", "media.transcript content needs media_id and source_id")
            document_id = transcript_document_id(str(resolved.data), content["media_id"], content["source_id"])
        if kind == RECAST_CHECKLIST_KIND and document_id is None:
            identity = _recast_checklist_identity(content) if isinstance(content, str) else None
            if identity is None:
                return _failure("validation_error", "h3_av.recast-checklist content needs filled Scene and Timeline header cells before creation; fill the header first, create once, and on conflict reopen the matching document")
            document_id = recast_checklist_document_id(str(resolved.data), identity[0], identity[1])
        key = idempotency_key or uuid.uuid4().hex
        return self._typed("create_document", resolved.data, document_id or "document:" + str(uuid.uuid5(uuid.NAMESPACE_URL, key)), kind, content, key=key, idempotency_key=key)

    def update(self, document: str, *, content: Any, expected_version: int, project: str | None = None, idempotency_key: str | None = None) -> DomainResult:
        """Replace one whole document with the content the caller read at *expected_version*.

        The kind is read from the stored document, never from a marker inside
        *content*, so a caller cannot choose which pack schema its write is checked
        against. A stale write is refused and names the version to re-read.
        """
        resolved = self._project(project)
        if not resolved.ok:
            return resolved
        stored = self._typed("get_document", resolved.data, document)
        if not stored.ok:
            return stored
        kind = stored.data.get("kind") if isinstance(stored.data, Mapping) else None
        if isinstance(kind, str):
            refused = _content_refusal(kind, content)
            if refused is not None:
                return refused
        key = idempotency_key or uuid.uuid4().hex
        result = self._typed("update_document", resolved.data, document, content=content, expected_version=expected_version, key=key, idempotency_key=key)
        return result if result.ok else self._stale_write(result, resolved.data, document, expected_version)

    def _stale_write(self, result: DomainResult, project_id: str, document: str, expected_version: int) -> DomainResult:
        """Name the version to send instead when the runtime refuses a stale write.

        The write is only attempted, never pre-checked: replaying the exact request
        of an update whose reply was lost must still reach the runtime's record of
        it. Nothing is written to the caller's file here.
        """
        if result.error.code not in _VERSION_CONFLICT_CODES:
            return result
        current = self._typed("get_document", project_id, document)
        actual = current.data.get("version") if current.ok and isinstance(current.data, Mapping) else None
        if not isinstance(actual, int):
            return result
        return DomainResult.failure(
            ErrorObject(
                result.error.code,
                f"{result.error.message}: document {document} is at version {actual}, not the "
                f"{expected_version} you sent. Read it again and retry with that version.",
                {**result.error.details, "document_id": document, "expected_version": expected_version, "actual_version": actual},
            ),
            idempotency_key=result.idempotency_key,
        )

    def checkout(self, document: str, *, file: str | Path, project: str | None = None) -> DomainResult:
        resolved = self._project(project)
        if not resolved.ok:
            return resolved
        result = self._typed("get_document", resolved.data, document)
        return self._checkout(result.data, file, scope="document", project_id=resolved.data, kind=result.data["kind"]) if result.ok else result


class Preferences(_DocumentFamily):
    def get(self, scope: str, *, project: str | None = None) -> DomainResult:
        if scope not in {"user", "project"} or (scope == "user" and project is not None):
            return _failure("validation_error", "Choose user or project scope; user preferences do not take a project.")
        return self._typed("get_preferences", scope, project_id=project)

    def update(self, scope: str, content: str, *, expected_version: int, project: str | None = None, idempotency_key: str | None = None) -> DomainResult:
        if scope not in {"user", "project"} or (scope == "user" and project is not None):
            return _failure("validation_error", "Choose user or project scope; user preferences do not take a project.")
        key = idempotency_key or uuid.uuid4().hex
        return self._typed("update_preferences", scope, content, expected_version=expected_version, project_id=project, key=key, idempotency_key=key)

    def view(self, *, project: str | None = None) -> DomainResult:
        user = self.get("user")
        if not user.ok:
            return user
        selected = self._project(project)
        if not selected.ok and (project or selected.error.code != "not_found"):
            return selected
        project_prefs = self.get("project", project=selected.data) if selected.ok else DomainResult.success(None)
        if not project_prefs.ok:
            return project_prefs
        return DomainResult.success({"user": user.data, "project": project_prefs.data, "precedence": "Current request > project preferences > user preferences > defaults"})

    def checkout(self, *, scope: str, file: str | Path, project: str | None = None) -> DomainResult:
        result = self.get(scope, project=project)
        return self._checkout(result.data, file, scope=scope, project_id=result.data.get("project_id"), kind="astrid.preferences") if result.ok else result

    def edit(self, *, scope: str, project: str | None = None, editor: str | None = None) -> DomainResult:
        command = editor or os.environ.get("EDITOR")
        try:
            command_args = _split_windows_command_line(command or "") if sys.platform == "win32" else shlex.split(command or "")
        except ValueError as exc:
            return _failure("editor_missing", str(exc))
        if not command_args:
            return _failure("editor_missing", "Set $EDITOR, or use preferences checkout/checkin with your editor.")
        directory = Path(tempfile.mkdtemp(prefix="astrid-preferences-"))
        path = directory / "preferences.md"
        result = self.checkout(scope=scope, file=path, project=project)
        if not result.ok:
            return result
        try:
            status = subprocess.run([*command_args, str(path)], check=False).returncode
            if status in {130, -2}:
                return DomainResult.success({"file": str(path), "changed": False, "cancelled": True})
            if status != 0:
                return _failure("editor_failed", "Editor exited without saving preferences to the runtime. Your working copy is preserved.", file=str(path), exit_code=status)
            return self.checkin(path)
        except KeyboardInterrupt:
            return DomainResult.success({"file": str(path), "changed": False, "cancelled": True})
        except OSError as exc:
            return _failure("editor_failed", str(exc), file=str(path))

"""Finding the pack that declares a document kind, its format version and its schema.

The declaration is matched by its full qualified id, so a pack id containing dots is
never mistaken for a prefix of another.  Every refusal names the pack, because a kind
that cannot produce exactly one usable schema must not read as undeclared.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from astrid.core.pack import discovery, document_kinds, loader
from astrid.core.pack.definition import PackDefinition
from astrid.core.pack.document_kinds import (
    DeclaredDocumentKind,
    DocumentKindError,
    find_document_kind,
)
from astrid.core.pack.loader import PackScan

NOTE_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "type": "object",
    "properties": {"title": {"type": "string"}},
    "required": ["title"],
}
NOTE_DECLARATION = {"format_version": 1, "schema": "schemas/note.json"}


def _manifest(
    pack_id: str, *, documents: dict[str, Any] | None = None, **extra: Any
) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "schema_version": 3,
        "id": pack_id,
        "name": pack_id.replace("_", " ").title(),
        "version": "0.1.0",
        "pack_api": "2.0",
        "documentation": {"kind": "none", "reason": "Test fixture."},
    }
    if documents is not None:
        manifest["documents"] = documents
    manifest.update(extra)
    return manifest


def _write_pack(root: Path, folder: str, manifest: dict[str, Any], *, schema: Any = None) -> Path:
    pack = root / folder
    (pack / "schemas").mkdir(parents=True, exist_ok=True)
    (pack / "pack.yaml").write_text(json.dumps(manifest), encoding="utf-8")
    if schema is not None:
        (pack / "schemas" / "note.json").write_text(json.dumps(schema), encoding="utf-8")
    return pack


def _declaring_pack(root: Path, folder: str, pack_id: str, declaration: dict[str, Any]) -> Path:
    """A pack, admitted, that declares ``<pack_id>.note``."""
    return _write_pack(
        root, folder, _manifest(pack_id, documents={"note": declaration}), schema=NOTE_SCHEMA
    )


def _definition(root: Path, pack_id: str, documents: dict[str, Any]) -> PackDefinition:
    """One pack as the scan hands it over, for cases admission cannot reach yet."""
    return PackDefinition(
        id=pack_id,
        name=pack_id,
        version="0.1.0",
        root=root,
        manifest_path=root / "pack.yaml",
        metadata={},
        documents=documents,
    )


@pytest.fixture
def pack_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """An isolated bundled root and user collection, with nothing else configured."""
    bundled = tmp_path / "bundled"
    collection = Path.home() / "Astrid" / "packs"
    bundled.mkdir(parents=True)
    collection.mkdir(parents=True)
    monkeypatch.setattr(loader, "packs_root", lambda: bundled)
    monkeypatch.setenv("ASTRID_PACKS_PATH", "")
    return bundled, collection


def test_a_bundled_pack_declaration_is_returned(pack_roots):
    bundled, _ = pack_roots
    pack = _declaring_pack(bundled, "field_notes", "field_notes", NOTE_DECLARATION)

    declaration = find_document_kind("field_notes.note")

    assert isinstance(declaration, DeclaredDocumentKind)
    assert declaration.kind == "field_notes.note"
    assert declaration.pack.id == "field_notes"
    assert declaration.format_version == 1
    assert declaration.schema == NOTE_SCHEMA
    assert declaration.schema_path == (pack / "schemas" / "note.json").resolve()


def test_an_installed_pack_in_the_user_collection_is_returned(pack_roots):
    _, collection = pack_roots
    _declaring_pack(
        collection, "notes", "notes", {"format_version": "v1", "schema": "schemas/note.json"}
    )

    declaration = find_document_kind("notes.note")

    assert declaration is not None
    assert declaration.pack.id == "notes"
    assert declaration.format_version == "v1"


def test_an_inline_schema_is_loaded_from_the_manifest(pack_roots):
    bundled, _ = pack_roots
    _write_pack(
        bundled,
        "field_notes",
        _manifest("field_notes", documents={"note": {"format_version": 1, "schema": NOTE_SCHEMA}}),
    )

    declaration = find_document_kind("field_notes.note")

    assert declaration is not None
    assert declaration.schema == NOTE_SCHEMA
    assert declaration.schema_path is None


def test_a_hidden_pack_still_owns_its_kinds(pack_roots):
    bundled, _ = pack_roots
    _write_pack(
        bundled,
        "field_notes",
        _manifest(
            "field_notes",
            visibility="hidden",
            documents={"note": {"format_version": 1, "schema": "schemas/note.json"}},
        ),
        schema=NOTE_SCHEMA,
    )

    assert find_document_kind("field_notes.note") is not None


@pytest.mark.parametrize(
    "kind",
    [
        "field_notes.note.extra",
        "field_notes.notes",
        "field_notes",
        "notes.note",
        "unknown.note",
        "",
    ],
)
def test_an_undeclared_kind_returns_none(pack_roots, kind):
    bundled, collection = pack_roots
    _declaring_pack(bundled, "field_notes", "field_notes", NOTE_DECLARATION)
    _write_pack(collection, "plain", _manifest("plain"))

    assert find_document_kind(kind) is None


def test_a_pack_id_containing_dots_is_matched_whole(tmp_path):
    """The kind is never split at its first dot, so a dotted pack id resolves."""
    pack_dir = tmp_path / "field.notes"
    (pack_dir / "schemas").mkdir(parents=True)
    (pack_dir / "schemas" / "note.json").write_text(json.dumps(NOTE_SCHEMA), encoding="utf-8")
    pack = _definition(pack_dir, "field.notes", {"note": NOTE_DECLARATION})
    scan = PackScan((pack,), ())

    declaration = document_kinds._resolve_document_kind("field.notes.note", scan)

    assert declaration is not None
    assert declaration.pack.id == "field.notes"
    assert declaration.schema == NOTE_SCHEMA
    assert document_kinds._resolve_document_kind("field.note", scan) is None


def test_two_packs_declaring_one_kind_are_refused_naming_both(tmp_path):
    left_dir, right_dir = tmp_path / "one" / "field_notes", tmp_path / "two" / "field_notes"
    for pack_dir in (left_dir, right_dir):
        (pack_dir / "schemas").mkdir(parents=True)
        (pack_dir / "schemas" / "note.json").write_text(json.dumps(NOTE_SCHEMA), encoding="utf-8")
    left = _definition(left_dir, "field_notes", {"note": NOTE_DECLARATION})
    right = _definition(right_dir, "field_notes", {"note": NOTE_DECLARATION})

    with pytest.raises(DocumentKindError) as refused:
        document_kinds._resolve_document_kind("field_notes.note", PackScan((left, right), ()))

    message = str(refused.value)
    assert "more than one pack" in message
    assert str(left.manifest_path) in message and str(right.manifest_path) in message
    assert refused.value.kind == "field_notes.note"
    assert refused.value.packs == ("field_notes", "field_notes")


def test_a_missing_schema_file_is_refused_naming_the_pack(pack_roots):
    bundled, _ = pack_roots
    _write_pack(
        bundled,
        "field_notes",
        _manifest("field_notes", documents={"note": NOTE_DECLARATION}),
    )

    with pytest.raises(DocumentKindError) as refused:
        find_document_kind("field_notes.note")

    message = str(refused.value)
    assert "field_notes" in message and "quarantined" in message
    assert "schemas/note.json" in message
    assert refused.value.packs == ("field_notes",)


@pytest.mark.parametrize(
    "schema_text, problem",
    [
        ('{"type": "nonsense"}', "not a valid JSON Schema"),
        ("not json {", "JSON Schema"),
        ("[1, 2]", "must be a JSON object or boolean"),
    ],
)
def test_a_broken_schema_is_refused_naming_the_pack(pack_roots, schema_text, problem):
    bundled, _ = pack_roots
    pack = _declaring_pack(bundled, "field_notes", "field_notes", NOTE_DECLARATION)
    (pack / "schemas" / "note.json").write_text(schema_text, encoding="utf-8")

    with pytest.raises(DocumentKindError) as refused:
        find_document_kind("field_notes.note")

    assert problem in str(refused.value)
    assert "field_notes" in str(refused.value) and "note.json" in str(refused.value)


def test_a_quarantined_pack_that_declares_the_kind_is_refused(pack_roots):
    bundled, _ = pack_roots
    _write_pack(
        bundled,
        "field_notes",
        _manifest("field_notes", version=1, documents={"note": NOTE_DECLARATION}),
        schema=NOTE_SCHEMA,
    )

    with pytest.raises(DocumentKindError) as refused:
        find_document_kind("field_notes.note")

    message = str(refused.value)
    assert "quarantined" in message and "'field_notes'" in message


def test_a_quarantined_pack_with_an_unreadable_manifest_refuses_its_namespace(pack_roots):
    bundled, _ = pack_roots
    pack = bundled / "field_notes"
    pack.mkdir(parents=True)
    (pack / "pack.yaml").write_text("id: [unclosed\n", encoding="utf-8")

    with pytest.raises(DocumentKindError) as refused:
        find_document_kind("field_notes.note")

    assert "quarantined" in str(refused.value) and "field_notes" in str(refused.value)
    assert find_document_kind("other.note") is None


def test_a_schema_that_vanishes_after_the_scan_is_refused(pack_roots):
    bundled, _ = pack_roots
    pack = _declaring_pack(bundled, "field_notes", "field_notes", NOTE_DECLARATION)
    scan = loader.scan_configured_packs(include_hidden=True)
    (pack / "schemas" / "note.json").unlink()

    with pytest.raises(DocumentKindError) as refused:
        document_kinds._resolve_document_kind("field_notes.note", scan)

    assert "cannot read" in str(refused.value) and "field_notes" in str(refused.value)


def test_one_command_reads_each_manifest_once(pack_roots, monkeypatch):
    bundled, collection = pack_roots
    _declaring_pack(bundled, "field_notes", "field_notes", NOTE_DECLARATION)
    _declaring_pack(collection, "notes", "notes", NOTE_DECLARATION)
    manifest = bundled / "field_notes" / "pack.yaml"
    read: list[Path] = []
    load_manifest = loader.load_pack_manifest

    def counted(path, *args, **kwargs):
        if path == manifest:
            read.append(path)
        return load_manifest(path, *args, **kwargs)

    monkeypatch.setattr(loader, "load_pack_manifest", counted)
    with discovery.pack_discovery_scope():
        for _ in range(3):
            assert find_document_kind("field_notes.note") is not None
        assert find_document_kind("notes.note") is not None

    assert read == [manifest]


# ---------------------------------------------------------------------------
# One broken pack refuses only the kinds it owns (RS1.11).
# ---------------------------------------------------------------------------


def _broken_manifest(pack_id: str) -> dict[str, Any]:
    """A manifest that is quarantined while still naming *pack_id* and a note kind."""
    return _manifest(pack_id, version=1, documents={"note": NOTE_DECLARATION})


def test_a_broken_pack_in_another_folder_cannot_claim_a_good_packs_kind(pack_roots):
    bundled, collection = pack_roots
    _declaring_pack(bundled, "field_notes", "field_notes", NOTE_DECLARATION)
    _write_pack(collection, "field_notes_copy", _broken_manifest("field_notes"), schema=NOTE_SCHEMA)

    declaration = find_document_kind("field_notes.note")

    assert declaration is not None and declaration.pack.root == (bundled / "field_notes").resolve()


def test_a_valid_pack_in_another_folder_cannot_take_over_a_kind(pack_roots):
    bundled, collection = pack_roots
    _declaring_pack(bundled, "field_notes", "field_notes", NOTE_DECLARATION)
    _declaring_pack(collection, "field_notes_copy", "field_notes", NOTE_DECLARATION)

    declaration = find_document_kind("field_notes.note")

    assert declaration is not None and declaration.pack.root == (bundled / "field_notes").resolve()


def test_a_manifest_that_is_not_text_refuses_only_its_own_namespace(pack_roots):
    bundled, collection = pack_roots
    _declaring_pack(bundled, "field_notes", "field_notes", NOTE_DECLARATION)
    (collection / "broken_utf8").mkdir()
    (collection / "broken_utf8" / "pack.yaml").write_bytes(b"id: \xff\xfe\x00 not text\n")

    assert find_document_kind("field_notes.note") is not None
    with pytest.raises(DocumentKindError) as refused:
        find_document_kind("broken_utf8.note")
    assert "broken_utf8" in str(refused.value) and "quarantined" in str(refused.value)
    assert find_document_kind("other.note") is None


def test_a_quarantined_pack_with_unreadable_documents_refuses_its_namespace(pack_roots):
    bundled, _ = pack_roots
    _write_pack(
        bundled,
        "field_notes",
        _manifest("field_notes", version=1, documents=["not", "a", "mapping"]),
    )

    with pytest.raises(DocumentKindError) as refused:
        find_document_kind("field_notes.note")

    assert "field_notes" in str(refused.value)


class _ManagedCheckout:
    """A managed pack kept the way ``source_setup`` keeps it: a clean Git checkout."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pack_id: str) -> None:
        import subprocess

        from astrid.core.pack import source_setup

        self.pack_id = pack_id
        data = tmp_path / "managed-data"
        checkout = data / pack_id / ("0" * 40)
        _declaring_pack(checkout.parent, checkout.name, pack_id, NOTE_DECLARATION)

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(checkout), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                check=True, capture_output=True, text=True,
            ).stdout.strip()

        git("init", "-q")
        git("add", "-A")
        git("commit", "-q", "-m", "pack")
        revision = git("rev-parse", "HEAD")
        final = data / pack_id / revision
        checkout.rename(final)
        self.checkout = final
        record = source_setup.InstalledSource(
            pack_id, final.resolve(), "https://example.invalid/repo.git", revision, ".",
            hashlib.sha256((final / "pack.yaml").read_bytes()).hexdigest(), source_setup._tree_digest(final),
        )
        state = tmp_path / "pack-sources.json"
        state.write_text(json.dumps({
            "version": source_setup.SOURCE_STATE_VERSION,
            "active": {pack_id: record.to_dict()}, "cached": {}, "disabled": [],
        }), encoding="utf-8")
        monkeypatch.setenv(source_setup.SOURCE_STATE_ENV, str(state))
        self.state = state

    def make_dirty(self) -> None:
        (self.checkout / "stray.txt").write_text("edited here\n", encoding="utf-8")


def test_a_dirty_managed_checkout_refuses_only_its_own_kinds(pack_roots, tmp_path, monkeypatch):
    bundled, collection = pack_roots
    _declaring_pack(bundled, "field_notes", "field_notes", NOTE_DECLARATION)
    _declaring_pack(collection, "notes", "notes", NOTE_DECLARATION)
    managed = _ManagedCheckout(tmp_path, monkeypatch, "managed_notes")
    assert find_document_kind("managed_notes.note") is not None
    managed.make_dirty()

    with pytest.raises(DocumentKindError) as refused:
        find_document_kind("managed_notes.note")

    assert "managed_notes" in str(refused.value) and "dirty" in str(refused.value)
    assert find_document_kind("field_notes.note") is not None
    assert find_document_kind("notes.note") is not None
    assert find_document_kind("nobody_owns.note") is None


def test_an_unreadable_managed_inventory_never_lets_an_unowned_kind_through(
    pack_roots, tmp_path, monkeypatch,
):
    bundled, _ = pack_roots
    _declaring_pack(bundled, "field_notes", "field_notes", NOTE_DECLARATION)
    managed = _ManagedCheckout(tmp_path, monkeypatch, "managed_notes")
    managed.state.write_text("{not json", encoding="utf-8")

    assert find_document_kind("field_notes.note") is not None
    with pytest.raises(DocumentKindError) as refused:
        find_document_kind("managed_notes.note")
    assert "managed" in str(refused.value) and "cannot be read" in str(refused.value)


def test_the_checked_write_route_refuses_an_unowned_kind_but_keeps_astrids_own(
    pack_roots, tmp_path, monkeypatch,
):
    from astrid.sdk.documents import ASTRID_DOCUMENT_KINDS, _content_refusal

    bundled, _ = pack_roots
    _declaring_pack(bundled, "field_notes", "field_notes", NOTE_DECLARATION)
    managed = _ManagedCheckout(tmp_path, monkeypatch, "managed_notes")
    managed.state.write_text("{not json", encoding="utf-8")

    assert _content_refusal("field_notes.note", {"title": "ok"}) is None
    assert all(_content_refusal(kind, {}) is None for kind in ASTRID_DOCUMENT_KINDS)
    refused = _content_refusal("managed_notes.note", {"title": "ok"})
    assert refused is not None and not refused.ok
    assert "cannot be checked" in refused.error.message

"""Checked writes: a pack declares its format once, and every write is refused the same way.

Every shared vector in ``examples/packs/field_notes/vectors.json`` is driven through the
real ``documents create`` and ``documents update`` paths — the same CLI the MCP tools are
generated from — against an isolated bundled root holding the example pack. The runtime is
an in-process fake that answers with the Runtime's own codes, so these tests are about
Astrid's checks, not a database.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from astrid.core.cli.domain_product import run_product_family
from astrid.core.pack import loader
from astrid.sdk.client import AstridClient
from astrid.sdk.remote import RemoteAstridClient
from astrid.sdk.workspace_client import WorkspaceClientError

REPO = Path(__file__).resolve().parents[3]
EXAMPLE_PACK = REPO / "examples" / "packs" / "field_notes"
VECTORS = json.loads((EXAMPLE_PACK / "vectors.json").read_text(encoding="utf-8"))
PORTABLE_CASES = json.loads((EXAMPLE_PACK / "schemas/portable-vectors.json").read_text(encoding="utf-8"))

KIND = VECTORS["kind"]
MARKER = VECTORS["marker"]
DATA_CASES = VECTORS["data"]
REFUSED_SCHEMAS = [case for case in VECTORS["schemas"] if case["expect"] == "refused"]
VALID_DOCUMENT = copy.deepcopy(DATA_CASES[1]["document"])
DOCUMENT_ID = "document:field-note-1"


class Runtime:
    """The document routes, in process: rows, exact replay, and version conflicts."""

    def __init__(self) -> None:
        self.endpoint = "http://127.0.0.1:1234"
        self._last_handshake = {"realm_id": "realm-a", "actor_id": "actor-a"}
        self.selected = "project-a"
        self.rows: dict[str, dict] = {}
        self.replays: dict[str, list] = {}
        self.writes: list[tuple] = []

    def get_project(self, ref):
        return {"project_id": {"slug-a": "project-a"}.get(ref, ref)}

    def current_project(self):
        return {"project": {"project_id": self.selected}}

    def create_document(self, project, doc, kind, content, *, idempotency_key):
        self.writes.append(("create", doc, kind, copy.deepcopy(content)))
        if doc in self.rows:
            raise WorkspaceClientError(409, "conflict", "document already exists", {"document_id": doc})
        self.rows[doc] = {"project_id": project, "document_id": doc, "kind": kind,
                          "content": copy.deepcopy(content), "version": 1}
        return {"data": copy.deepcopy(self.rows[doc]), "receipt": None}

    def get_document(self, project, doc):
        row = self.rows.get(doc)
        if row is None or row["project_id"] != project:
            raise WorkspaceClientError(404, "not_found", "document not found", {"document_id": doc})
        return copy.deepcopy(row)

    def update_document(self, project, doc, *, content, expected_version, idempotency_key):
        self.writes.append(("update", doc, copy.deepcopy(content), expected_version))
        row = self.rows.get(doc)
        if row is None or row["project_id"] != project:
            raise WorkspaceClientError(404, "not_found", "document not found", {"document_id": doc})
        submitted = [doc, content, expected_version]
        if idempotency_key in self.replays:
            body, result = self.replays[idempotency_key]
            if submitted != body:
                raise WorkspaceClientError(409, "idempotency_conflict", "key reused for another write", {})
            return copy.deepcopy(result)
        if row["version"] != expected_version:
            raise WorkspaceClientError(409, "conflict", "document version conflict",
                                       {"expected": expected_version, "actual": row["version"]})
        row.update(content=copy.deepcopy(content), version=expected_version + 1)
        result = {"data": copy.deepcopy(row), "receipt": None}
        self.replays[idempotency_key] = [copy.deepcopy(submitted), copy.deepcopy(result)]
        return result


@pytest.fixture
def pack_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated bundled root holding the example pack, with nothing else configured."""
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    shutil.copytree(EXAMPLE_PACK, bundled / "field_notes")
    monkeypatch.setattr(loader, "packs_root", lambda: bundled)
    monkeypatch.setenv("ASTRID_PACKS_PATH", "")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return bundled


@pytest.fixture
def client(pack_root: Path) -> tuple[AstridClient, Runtime]:
    runtime = Runtime()
    return AstridClient(remote=RemoteAstridClient(runtime)), runtime


def _install_pack(root: Path, pack_id: str, schema: Any, *, schema_name: str = "note.schema.json",
                  format_keys: tuple[str, ...] = ("note",)) -> Path:
    """A pack that declares ``<pack_id>.<format>`` for each key, with *schema* as given."""
    pack = root / pack_id
    (pack / "schemas").mkdir(parents=True)
    (pack / "pack.yaml").write_text(
        yaml.safe_dump({
            "schema_version": 3,
            "id": pack_id,
            "name": pack_id,
            "version": "0.1.0",
            "pack_api": "2.3",
            "documents": {key: {"format_version": 1, "schema": f"schemas/{schema_name}"} for key in format_keys},
        }),
        encoding="utf-8",
    )
    (pack / "schemas" / schema_name).write_text(json.dumps(schema), encoding="utf-8")
    return pack


def _submitted(tmp_path: Path, value: Any, name: str = "note.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def _envelope(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


def _create(client: AstridClient, content: Any, *, kind: str = KIND, document_id: str | None = DOCUMENT_ID):
    return client.documents.create(kind=kind, content=content, project="slug-a", document_id=document_id)


def _case_id(case: dict[str, Any]) -> str:
    return case["name"]


@pytest.mark.parametrize("case", PORTABLE_CASES, ids=_case_id)
def test_portable_schema_writes(pack_root, client, case):
    """Check the same serialized values as the panel, including unconstrained fields."""
    c, runtime = client
    _install_pack(pack_root, "checked_notes", case["schema"])
    kind = "checked_notes.note"
    submitted = json.dumps(case["document"])
    created = _create(c, json.loads(submitted), kind=kind)
    if case["expect"] == "valid":
        assert created.ok, created.error
        assert json.dumps(runtime.rows[DOCUMENT_ID]["content"]) == submitted
    else:
        assert not created.ok and not runtime.writes
        runtime.rows[DOCUMENT_ID] = {
            "project_id": "project-a", "document_id": DOCUMENT_ID, "kind": kind, "version": 1, "content": {},
        }

    updated = c.documents.update(DOCUMENT_ID, content=json.loads(submitted), expected_version=1, project="slug-a")
    if case["expect"] == "valid":
        assert updated.ok, updated.error
        assert json.dumps(updated.data["content"]) == submitted
        assert runtime.rows[DOCUMENT_ID]["version"] == 2
        return

    assert not updated.ok and not runtime.writes
    for result in (created, updated):
        assert result.error.code == "validation_error"
        message = result.error.message
        assert f"at {case['path'] or '<root>'}:" in message, message
        assert ("outside the supported draft-07 subset" in message) == (case["expect"] == "refused")
        if case["path"] == "pattern":
            assert case["schema"]["pattern"] in message and "[0-9]" in message


@pytest.mark.parametrize("case", DATA_CASES, ids=_case_id)
def test_create_drives_every_data_vector(client, tmp_path, capsys, case):
    c, runtime = client
    status = run_product_family("documents", [
        "create", "--kind", KIND, "--format", "json", "--document-id", DOCUMENT_ID,
        "--file", str(_submitted(tmp_path, case["document"])), "--json",
    ], client=c)

    if case["expect"] == "valid":
        assert status == 0
        assert runtime.rows[DOCUMENT_ID]["content"] == case["document"]
        return

    assert status == 1
    error = _envelope(capsys)["error"]
    assert error["code"] == "validation_error"
    assert f"at {case['path']}:" in error["message"], error["message"]
    assert runtime.rows == {} and [w for w in runtime.writes if w[0] == "create"] == []


@pytest.mark.parametrize("case", DATA_CASES, ids=_case_id)
def test_update_drives_every_data_vector(client, tmp_path, capsys, case):
    c, runtime = client
    created = _create(c, VALID_DOCUMENT)
    assert created.ok and created.data["version"] == 1

    status = run_product_family("documents", [
        "update", DOCUMENT_ID, "--expected-version", "1", "--format", "json",
        "--file", str(_submitted(tmp_path, case["document"])), "--project", "slug-a", "--json",
    ], client=c)

    if case["expect"] == "valid":
        assert status == 0
        assert runtime.rows[DOCUMENT_ID]["content"] == case["document"]
        assert runtime.rows[DOCUMENT_ID]["version"] == 2
        return

    assert status == 1
    error = _envelope(capsys)["error"]
    assert error["code"] == "validation_error"
    assert f"at {case['path']}:" in error["message"], error["message"]
    assert runtime.rows[DOCUMENT_ID]["content"] == VALID_DOCUMENT
    assert runtime.rows[DOCUMENT_ID]["version"] == 1


@pytest.mark.parametrize("case", REFUSED_SCHEMAS, ids=_case_id)
def test_a_declared_schema_outside_the_subset_refuses_create_and_update(pack_root, case):
    """A schema Astrid cannot check refuses the write rather than being skipped."""
    schema = (
        json.loads((EXAMPLE_PACK / case["schema_path"]).read_text(encoding="utf-8"))
        if "schema_path" in case
        else case["schema"]
    )
    _install_pack(pack_root, "checked_notes", schema)
    # `{"type": []}` is not a valid draft-07 schema at all, so the declaration is
    # refused before the subset is consulted; every other case names the keyword.
    expected = "not a valid JSON Schema" if case["path"] == "type" else f"at {case['path']}:"
    kind = "checked_notes.note"
    runtime = Runtime()
    c = AstridClient(remote=RemoteAstridClient(runtime))

    created = _create(c, VALID_DOCUMENT, kind=kind)
    assert not created.ok
    assert expected in created.error.message, created.error.message
    assert runtime.rows == {}

    # A document stored before its pack's schema left the subset is still checked
    # against the kind the runtime holds, so the update is refused too.
    runtime.rows[DOCUMENT_ID] = {"project_id": "project-a", "document_id": DOCUMENT_ID, "kind": kind,
                                 "content": copy.deepcopy(VALID_DOCUMENT), "version": 1}
    updated = c.documents.update(DOCUMENT_ID, content=case.get("document", VALID_DOCUMENT),
                                 expected_version=1, project="slug-a")
    assert not updated.ok
    assert expected in updated.error.message, updated.error.message
    assert runtime.rows[DOCUMENT_ID]["version"] == 1


def test_a_declared_schema_is_checked_before_the_content(pack_root):
    """An unchecked keyword is never mistaken for a document that happened to pass."""
    _install_pack(pack_root, "checked_notes", {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "type": "object",
        "additionalProperties": False,
        "properties": {"title": {"type": "string"}},
        "uniqueItems": True,
    })
    runtime = Runtime()
    c = AstridClient(remote=RemoteAstridClient(runtime))

    result = _create(c, {"colour": "red"}, kind="checked_notes.note")

    assert not result.ok
    assert "at uniqueItems:" in result.error.message
    assert "colour" not in result.error.message


def test_a_broken_declaration_refuses_the_write_with_its_message(pack_root):
    """A quarantined pack that claims the kind must not read as an undeclared one."""
    pack = _install_pack(pack_root, "checked_notes", {"type": "object"})
    (pack / "schemas" / "note.schema.json").unlink()
    runtime = Runtime()
    c = AstridClient(remote=RemoteAstridClient(runtime))

    refused = _create(c, {"title": "any"}, kind="checked_notes.note")

    assert not refused.ok
    assert "quarantined" in refused.error.message and "checked_notes" in refused.error.message
    assert runtime.rows == {}


def test_the_stored_kind_decides_the_schema_not_the_submitted_marker(client):
    """A caller cannot pick a schema by writing another pack's marker into the content."""
    c, runtime = client
    created = _create(c, VALID_DOCUMENT, kind="pack.brief")
    assert created.ok

    # A marker naming a declared kind does not pull that kind's schema in.
    without_a_pack = {**VALID_DOCUMENT, "colour": "red"}
    updated = c.documents.update(DOCUMENT_ID, content=without_a_pack, expected_version=1, project="slug-a")
    assert updated.ok
    assert runtime.rows[DOCUMENT_ID]["content"] == without_a_pack

    # The declared kind refuses the same marker when the pack's own schema is not met.
    stored = _create(c, VALID_DOCUMENT, kind=KIND, document_id="document:field-note-2")
    assert stored.ok
    rewritten = c.documents.update("document:field-note-2", content={**VALID_DOCUMENT, "schema": "pack.brief/v1"},
                                   expected_version=1, project="slug-a")
    assert not rewritten.ok
    assert "at schema:" in rewritten.error.message


def test_an_undeclared_kind_and_astrids_own_kinds_are_unchanged(client):
    c, runtime = client
    payload = {"anything": ["is", 1, None]}

    unchecked = _create(c, payload, kind="pack.brief")
    assert unchecked.ok and runtime.rows[DOCUMENT_ID]["content"] == payload

    transcript = {
        "media_id": "sha256:" + "5" * 64,
        "source_id": "astrid.narration",
        "language": "en",
        "segments": [],
    }
    own = c.documents.create(kind="media.transcript", content=transcript, project="slug-a")
    assert own.ok and own.data["kind"] == "media.transcript"
    assert c.documents.update(own.data["document_id"], content=transcript, expected_version=1, project="slug-a").ok


def test_an_unrelated_broken_pack_does_not_stop_a_write(pack_root, tmp_path):
    """A workspace with a pack Astrid sets aside still writes every other kind."""
    broken = pack_root / "broken_pack"
    broken.mkdir()
    (broken / "pack.yaml").write_text("id: [unclosed\n", encoding="utf-8")
    runtime = Runtime()
    c = AstridClient(remote=RemoteAstridClient(runtime))

    assert _create(c, VALID_DOCUMENT).ok
    assert _create(c, {"anything": True}, kind="pack.brief", document_id="document:brief").ok
    assert runtime.rows["document:brief"]["content"] == {"anything": True}


def test_a_pack_cannot_declare_astrids_own_kind(pack_root):
    """A pack called `media` may not refuse, or take over, Astrid's own transcript kind."""
    _install_pack(pack_root, "media", {"type": "object", "required": ["never"]},
                  format_keys=("transcript", "note"))
    runtime = Runtime()
    c = AstridClient(remote=RemoteAstridClient(runtime))

    transcript = {"media_id": "sha256:" + "5" * 64, "source_id": "astrid.narration", "segments": []}
    own = c.documents.create(kind="media.transcript", content=transcript, project="slug-a")
    assert own.ok, own.error
    assert runtime.rows[own.data["document_id"]]["content"] == transcript

    # Only Astrid's own kinds are skipped: the same pack's own kind is still checked.
    refused = _create(c, {"anything": True}, kind="media.note", document_id="document:media-note")
    assert not refused.ok and "at never:" in refused.error.message
    assert "document:media-note" not in runtime.rows


def test_a_duplicated_pack_refuses_only_its_own_kind(pack_root, tmp_path, monkeypatch):
    """A collection with one duplicated pack still writes every other kind."""
    first, second = tmp_path / "one", tmp_path / "two"
    first.mkdir()
    second.mkdir()
    _install_pack(first, "dup_pack", {"type": "object"})
    _install_pack(second, "dup_pack", {"type": "object"})
    monkeypatch.setenv("ASTRID_PACKS_PATH", os.pathsep.join((str(first), str(second))))
    runtime = Runtime()
    c = AstridClient(remote=RemoteAstridClient(runtime))

    # The duplicated pack's own kind cannot be resolved, so it is refused by name.
    duplicated = _create(c, {}, kind="dup_pack.note", document_id="document:dup")
    assert not duplicated.ok
    assert duplicated.error.code == "validation_error"
    assert str(first / "dup_pack" / "pack.yaml") in duplicated.error.message
    assert str(second / "dup_pack" / "pack.yaml") in duplicated.error.message
    assert "document:dup" not in runtime.rows

    # Astrid's own kind, and a kind no pack declares, are written as before.
    transcript = {"media_id": "sha256:" + "6" * 64, "source_id": "astrid.narration"}
    assert c.documents.create(kind="media.transcript", content=transcript, project="slug-a").ok
    unrelated = _create(c, {"anything": True}, kind="notes.note", document_id="document:notes")
    assert unrelated.ok and runtime.rows["document:notes"]["content"] == {"anything": True}

    # A kind whose pack is readable is still checked, not skipped.
    refused = _create(c, {**VALID_DOCUMENT, "colour": "red"})
    assert not refused.ok and "at colour:" in refused.error.message
    assert _create(c, copy.deepcopy(VALID_DOCUMENT)).ok


def test_a_failure_at_the_document_root_is_named_as_root(pack_root):
    """A root failure is named, and its raw path stays the one the App reports."""
    from astrid.core.pack.document_schema import check_document

    _install_pack(pack_root, "checked_notes", {"type": "object"})
    runtime = Runtime()
    c = AstridClient(remote=RemoteAstridClient(runtime))

    problem = check_document({"type": "object"}, [1, 2])
    assert (problem.path, problem.display_path) == ("", "<root>")

    refused = _create(c, [1, 2], kind="checked_notes.note")

    assert not refused.ok
    assert "at <root>: " in refused.error.message, refused.error.message
    assert refused.error.details["path"] == "<root>"
    assert runtime.rows == {}


def test_a_stale_version_names_the_current_one_and_writes_nothing(client):
    c, runtime = client
    assert _create(c, VALID_DOCUMENT).ok
    assert c.documents.update(DOCUMENT_ID, content={**VALID_DOCUMENT, "title": "Second"}, expected_version=1,
                              project="slug-a").ok

    stale = c.documents.update(DOCUMENT_ID, content={**VALID_DOCUMENT, "title": "Third"}, expected_version=1,
                               project="slug-a")

    assert not stale.ok
    assert stale.error.code == "conflict"
    assert "is at version 2" in stale.error.message
    assert stale.error.details["actual_version"] == 2 and stale.error.details["expected_version"] == 1
    assert runtime.rows[DOCUMENT_ID]["content"]["title"] == "Second"
    assert runtime.rows[DOCUMENT_ID]["version"] == 2


def test_the_cli_names_the_current_version_and_leaves_the_callers_file_alone(client, tmp_path, capsys):
    c, runtime = client
    assert _create(c, VALID_DOCUMENT).ok
    assert c.documents.update(DOCUMENT_ID, content={**VALID_DOCUMENT, "title": "Second"}, expected_version=1,
                              project="slug-a").ok
    document = copy.deepcopy(VALID_DOCUMENT)
    document["title"] = "Third"
    path = _submitted(tmp_path, document)
    before = path.read_bytes()

    status = run_product_family("documents", ["update", DOCUMENT_ID, "--expected-version", "1",
                                              "--format", "json", "--file", str(path), "--project", "slug-a"],
                                client=c)

    assert status == 1
    assert "is at version 2" in capsys.readouterr().err
    assert path.read_bytes() == before
    assert runtime.rows[DOCUMENT_ID]["content"]["title"] == "Second"


def test_the_cli_reports_the_saved_identity_and_version(client, tmp_path, capsys):
    c, _ = client
    assert _create(c, VALID_DOCUMENT).ok
    document = copy.deepcopy(VALID_DOCUMENT)
    document["title"] = "Second"

    status = run_product_family("documents", ["update", DOCUMENT_ID, "--expected-version", "1",
                                              "--format", "json", "--file", str(_submitted(tmp_path, document))],
                                client=c)

    assert status == 0
    assert capsys.readouterr().out.split() == [DOCUMENT_ID, KIND, "v2"]


def test_a_replayed_update_is_not_refused_as_stale(client):
    """The write is attempted, so the runtime can replay the reply the caller lost."""
    c, runtime = client
    assert _create(c, VALID_DOCUMENT).ok
    document = {**VALID_DOCUMENT, "title": "Second"}

    first = c.documents.update(DOCUMENT_ID, content=document, expected_version=1, project="slug-a", idempotency_key="k1")
    replay = c.documents.update(DOCUMENT_ID, content=document, expected_version=1, project="slug-a", idempotency_key="k1")

    assert first.ok and replay.ok
    assert replay.data["version"] == 2
    assert runtime.rows[DOCUMENT_ID]["version"] == 2
    assert [w for w in runtime.writes if w[0] == "update"] == [("update", DOCUMENT_ID, document, 1)] * 2

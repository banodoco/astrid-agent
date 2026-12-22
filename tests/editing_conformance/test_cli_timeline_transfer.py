"""A CLI-created media timeline survives archive transfer and remains editable."""
from __future__ import annotations

import copy
import hashlib
import io
import json
import subprocess
import zipfile
from types import SimpleNamespace

import pytest
from PIL import Image

import astrid.sdk.timeline_export as timeline_export
from astrid.packs.timeline.cli import build_parser
from tests.editing_conformance.test_native_batch_ingress import runtime  # noqa: F401


def invoke(world, capsys, project, *args):
    parsed = build_parser(world.client(real_http=True)).parse_args(
        [*args, '--project', project, '--json'])
    code = parsed.handler(parsed)
    output = capsys.readouterr()
    return code, json.loads(output.out or output.err)


@pytest.mark.integration
@pytest.mark.ffmpeg
def test_cli_media_timeline_export_import_is_one_editable_commit(runtime, tmp_path, capsys):  # noqa: F811
    world = runtime
    source_project = world.project
    code, created = invoke(world, capsys, source_project, 'create', 'transfer-source',
                           '--idempotency-key', 'create-transfer-source')
    assert code == 0 and created['ok'], created

    image = tmp_path / 'card.png'
    Image.new('RGB', (16, 16), 'orange').save(image)
    video = tmp_path / 'source.mp4'
    subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-f', 'lavfi',
                    '-i', 'color=c=blue:s=16x16:r=30:d=4', '-c:v', 'libx264',
                    '-pix_fmt', 'yuv420p', str(video)], check=True, capture_output=True)

    code, still = invoke(world, capsys, source_project, 'edit', 'transfer-source',
                         '--add-layer', 'media', '--layer-asset', str(image), '--on', '0',
                         '--for', '2', '--id', 'still', '--idempotency-key', 'source-still')
    assert code == 0 and still['ok'], still
    code, moving = invoke(world, capsys, source_project, 'edit', 'transfer-source',
                          '--add-layer', 'media', '--layer-asset', str(video), '--on', '2',
                          '--for', '3', '--id', 'moving', '--idempotency-key', 'source-video')
    assert code == 0 and moving['ok'], moving

    archive = tmp_path / 'transfer.astrid'
    code, exported = invoke(world, capsys, source_project, 'export', 'transfer-source',
                            '--out', str(archive))
    assert code == 0 and exported['ok'] and archive.is_file(), exported

    # Creating the destination project through the Runtime service keeps this test
    # focused on the public CLI timeline transfer and edit paths.
    target = world.service().create_project({'slug': 'transfer-target', 'name': 'Transfer target'})['id']
    code, imported = invoke(world, capsys, target, 'import', str(archive), '--name', 'received')
    assert code == 0 and imported['ok'], imported
    timeline = imported['data'].get('timeline') or imported['data'].get('timeline_id')
    assert timeline

    code, shown = invoke(world, capsys, target, 'show', timeline, '--published', '--layers')
    assert code == 0 and shown['ok'], shown
    shown_text = json.dumps(shown['data'])
    assert 'still' in shown_text and 'moving' in shown_text
    shown_clips = shown['data']['clips']
    fields = {clip['clip_id']: clip for clip in shown_clips}
    assert fields['still']['clip_type']
    assert fields['still']['asset_id']
    assert fields['still']['authored_fields']['asset']
    assert fields['moving']['clip_type']
    assert fields['moving']['asset_id']
    assert fields['moving']['authored_fields']['asset']
    assert {key: fields['moving']['authored_fields'][key] for key in ('from', 'to')} == {
        'from': 0, 'to': 3,
    }

    code, cli_history = invoke(world, capsys, target, 'history', timeline)
    assert code == 0 and cli_history['ok'], cli_history
    assert len(cli_history['data']['revisions']) == 1
    assert cli_history['data']['revisions'][0]['source'] == 'cli'
    history = world.service().list_timeline_commits(target, timeline, authorize=lambda: None)
    assert len(history['items']) == 1
    initial = history['items'][0]
    assert initial['source'] == {'via': 'cli'}
    assert imported['data']['new_publication_id'] == initial['publication_id']

    world.restart()
    code, durable_history = invoke(world, capsys, target, 'history', timeline)
    assert code == 0 and durable_history['ok'], durable_history
    assert len(durable_history['data']['revisions']) == 1
    assert durable_history['data']['revisions'][0]['source'] == 'cli'

    before = json.loads(json.dumps(shown['data']))
    code, edited = invoke(world, capsys, target, 'edit', timeline, '--clip', 'moving',
                          '--trim-in', '0.5', '--trim-out', '2.5',
                          '--idempotency-key', 'edit-imported')
    assert code == 0 and edited['ok'], edited
    edited_history = world.service().list_timeline_commits(target, timeline, authorize=lambda: None)
    assert len(edited_history['items']) == 2

    code, undone = invoke(world, capsys, target, 'undo', timeline, '--commit',
                          edited['receipt']['receipt_id'], '--idempotency-key', 'undo-imported')
    assert code == 0 and undone['ok'], undone
    code, restored = invoke(world, capsys, target, 'show', timeline, '--published', '--layers')
    assert code == 0 and restored['ok'], restored
    restored_clips = {clip['clip_id']: clip for clip in restored['data']['clips']}
    assert restored_clips['still'] == fields['still']
    assert restored_clips['moving'] == fields['moving']
    assert restored['data']['clips'] == before['clips']

    code, after_undo = invoke(world, capsys, target, 'history', timeline)
    assert code == 0 and after_undo['ok'], after_undo
    assert len(after_undo['data']['revisions']) == 3
    code, next_edit = invoke(world, capsys, target, 'edit', timeline, '--clip', 'moving',
                             '--on', '4', '--idempotency-key', 'edit-after-undo')
    assert code == 0 and next_edit['ok'], next_edit
    assert len(world.service().list_timeline_commits(
        target, timeline, authorize=lambda: None)['items']) == 4


# --- ARC-3b (Plan 137): the sharing default in the CLI ----------------------
# Export previews a selection first: by default only the transcripts the
# timeline references are shared, --include-transcript picks extra matching
# documents, and --backup is the complete route. The receipt discloses the
# selection, and a head or selected transcript that changed after the
# preview refuses the export without replacing the destination.

_CLI_MEDIA = "sha256:" + hashlib.sha256(b"abc").hexdigest()
_CLI_MEDIA_DIGEST = _CLI_MEDIA.removeprefix("sha256:")
_CLI_PRODUCTION_ENTRY = f"transcripts/{_CLI_MEDIA_DIGEST}.production.json"
_CLI_DRAFT_ENTRY = f"transcripts/{_CLI_MEDIA_DIGEST}.draft.json"
_CLI_MEDIA_ENTRY = "media/" + _CLI_MEDIA_DIGEST


def _cli_transcript_doc(document_id, source_id, marker):
    return {
        "document_id": document_id,
        "kind": "media.transcript",
        "content": {
            "schema": "media.transcript/v1",
            "media_id": _CLI_MEDIA,
            "source_id": source_id,
            "marker": marker,
        },
    }


class _CliExportTransport:
    def __init__(self, documents, *, stale_after_preview=False):
        self.documents = documents
        self.stale_after_preview = stale_after_preview
        self.list_calls = 0
        self._generated = SimpleNamespace(
            _request=lambda *_args, expected, response_reader: response_reader(io.BytesIO(b"abc"))
        )

    def list_documents(self, project_id, *, cursor=None, limit=50, kind=None):
        self.list_calls += 1
        documents = copy.deepcopy(self.documents)
        if self.stale_after_preview and self.list_calls > 1:
            for row in documents:
                if row["document_id"] == "doc-production":
                    row["content"]["marker"] = "edited-body"
        return documents, None

    def list_timelines(self, project_id, *, cursor=None, limit=50):
        return [{"timeline_id": "main", "name": "Fixture"}], None

    def get_project_object_location(self, project_id, object_id):
        return {
            "verified": True,
            "object_id": object_id,
            "digest": object_id.removeprefix("sha256:"),
            "size": 3,
            "media_type": "audio/wav",
            "filename": "clip.wav",
        }


@pytest.fixture
def _cli_export_media(monkeypatch):
    monkeypatch.setattr(
        timeline_export,
        "compile_authoring_candidate",
        lambda _bundle: SimpleNamespace(publication={
            "dependency_manifest": {"media": [{"media_id": _CLI_MEDIA}]},
        }),
    )


def _cli_export_client(transport):
    bundle = {
        "parent": {
            "revision_id": "parent-1",
            "config": {"bundle": {"transcriptReferences": {
                "schema": "media.transcript.references/v1",
                "associations": [{"documentId": "doc-production"}],
            }}},
            "clips": [],
        },
        "shots": {},
    }

    def open_bundle(project, ref):
        return SimpleNamespace(ok=True, data={
            "bundle": copy.deepcopy(bundle),
            "project_id": "project-1",
            "timeline_id": "main",
        })

    return SimpleNamespace(
        _transport=transport,
        timelines=SimpleNamespace(open_bundle=open_bundle),
    )


def _cli_export_documents():
    return [
        _cli_transcript_doc("doc-draft", "draft", "draft-body"),
        _cli_transcript_doc("doc-production", "production", "production-body"),
    ]


def _cli_export_invoke(client, capsys, *args):
    parsed = build_parser(client).parse_args([*args, '--project', 'slug', '--json'])
    code = parsed.handler(parsed)
    output = capsys.readouterr()
    return code, json.loads(output.out or output.err)


def _cli_archive_bodies(path):
    with zipfile.ZipFile(path) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def test_cli_export_shares_referenced_transcripts_only_by_default(_cli_export_media, tmp_path, capsys):
    client = _cli_export_client(_CliExportTransport(_cli_export_documents()))
    archive = tmp_path / 'film.astrid'

    code, exported = _cli_export_invoke(client, capsys, 'export', 'main', '--out', str(archive))

    assert code == 0 and exported['ok'], exported
    bodies = _cli_archive_bodies(archive)
    assert set(bodies) == {"manifest.json", "timeline.json", _CLI_PRODUCTION_ENTRY, _CLI_MEDIA_ENTRY}
    assert all(b"draft-body" not in body for body in bodies.values())
    assert exported['data']['transcripts'] == [_CLI_PRODUCTION_ENTRY]
    assert exported['data']['selection'] == {
        "mode": "referenced",
        "referenced_transcripts": ["doc-production"],
        "included_transcripts": ["doc-production"],
        "extra_transcripts": [],
        "excluded_transcripts": ["doc-draft"],
    }


def test_cli_export_backup_discloses_extra_transcripts(_cli_export_media, tmp_path, capsys):
    client = _cli_export_client(_CliExportTransport(_cli_export_documents()))
    archive = tmp_path / 'backup.astrid'

    code, exported = _cli_export_invoke(client, capsys, 'export', 'main', '--backup', '--out', str(archive))

    assert code == 0 and exported['ok'], exported
    bodies = _cli_archive_bodies(archive)
    assert set(bodies) == {
        "manifest.json", "timeline.json", _CLI_PRODUCTION_ENTRY, _CLI_DRAFT_ENTRY, _CLI_MEDIA_ENTRY,
    }
    assert json.loads(bodies[_CLI_DRAFT_ENTRY])["marker"] == "draft-body"
    assert exported['data']['selection'] == {
        "mode": "backup",
        "referenced_transcripts": ["doc-production"],
        "included_transcripts": ["doc-draft", "doc-production"],
        "extra_transcripts": ["doc-draft"],
        "excluded_transcripts": [],
    }


def test_cli_export_include_transcript_picks_one_extra_document(_cli_export_media, tmp_path, capsys):
    client = _cli_export_client(_CliExportTransport(_cli_export_documents()))
    archive = tmp_path / 'picked.astrid'

    code, exported = _cli_export_invoke(
        client, capsys, 'export', 'main', '--include-transcript', 'doc-draft', '--out', str(archive),
    )

    assert code == 0 and exported['ok'], exported
    assert set(_cli_archive_bodies(archive)) == {
        "manifest.json", "timeline.json", _CLI_PRODUCTION_ENTRY, _CLI_DRAFT_ENTRY, _CLI_MEDIA_ENTRY,
    }
    assert exported['data']['selection'] == {
        "mode": "referenced",
        "referenced_transcripts": ["doc-production"],
        "included_transcripts": ["doc-draft", "doc-production"],
        "extra_transcripts": ["doc-draft"],
        "excluded_transcripts": [],
    }

    # A complete backup takes no picks.
    code, refused = _cli_export_invoke(
        client, capsys, 'export', 'main', '--backup', '--include-transcript', 'doc-draft',
        '--out', str(tmp_path / 'refused.astrid'),
    )
    assert code != 0 and not refused['ok'], refused
    assert "complete backup selects every matching transcript" in refused['error']['message']
    assert not (tmp_path / 'refused.astrid').exists()


def test_cli_export_refuses_a_stale_selection_without_replacing_the_destination(
    _cli_export_media, tmp_path, capsys,
):
    transport = _CliExportTransport(_cli_export_documents(), stale_after_preview=True)
    client = _cli_export_client(transport)
    destination = tmp_path / 'out' / 'film.astrid'
    destination.parent.mkdir()
    destination.write_bytes(b"previous archive")

    code, exported = _cli_export_invoke(client, capsys, 'export', 'main', '--out', str(destination))

    assert code != 0 and not exported['ok'], exported
    assert "stale" in exported['error']['message']
    assert transport.list_calls == 2
    assert destination.read_bytes() == b"previous archive"
    assert [entry.name for entry in destination.parent.iterdir()] == ['film.astrid']


def test_cli_export_refuses_an_unknown_extra_transcript_without_replacing_the_destination(
    _cli_export_media, tmp_path, capsys,
):
    client = _cli_export_client(_CliExportTransport(_cli_export_documents()))
    destination = tmp_path / 'out' / 'film.astrid'
    destination.parent.mkdir()
    destination.write_bytes(b"previous archive")

    code, refused = _cli_export_invoke(
        client, capsys, 'export', 'main', '--include-transcript', 'nope', '--out', str(destination),
    )

    assert code == 1 and not refused['ok'], refused
    assert refused['error']['code'] == 'validation_error'
    assert refused['error']['message'] == (
        "selection includes transcript document(s) that could not be exported: nope"
    )
    assert destination.read_bytes() == b"previous archive"
    assert [entry.name for entry in destination.parent.iterdir()] == ['film.astrid']

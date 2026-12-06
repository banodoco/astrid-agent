"""Local Runtime image import metadata."""
import pytest

from tests.timeline.test_audio_import_runtime import realm, session_for  # noqa: F401,E402


@pytest.mark.parametrize('selected_before', [False, True])
def test_local_image_import_records_resolution(realm, tmp_path, selected_before):
    from PIL import Image
    from tests.timeline.test_function_media_replay import opened

    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    source = tmp_path / 'picture.png'
    Image.new('RGB', (16, 12), 'red').save(source)
    timeline = opened(session)
    if selected_before:
        # Reuse an existing project selection whose verified row omits still
        # dimensions, as happens when the same file was imported elsewhere.
        from astrid.sdk.timeline.media_add import _selection

        _selection(session, timeline.bundle, source)
    result = timeline.commit(lambda t: t.add(source, at=0, hold=1, id='picture'),
                                    idempotency_key='import-resolution')
    parent = result['data']['canonical_document']['parent_revision']['payload']
    asset = parent['clips'][0]['asset']
    assert parent['registry']['assets'][asset]['resolution'] == '16x12'

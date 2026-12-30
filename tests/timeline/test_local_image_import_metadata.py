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


def test_unprobeable_visual_file_is_refused_not_saved_without_resolution(tmp_path):
    from astrid.sdk.timeline._common import TimelineEditError
    from astrid.sdk.timeline.media_add import _with_local_dimensions

    broken = tmp_path / 'broken.png'
    broken.write_bytes(b'not an image')
    with pytest.raises(TimelineEditError):
        _with_local_dimensions({'media_type': 'image/png'}, broken)


def test_unprobeable_video_file_is_refused(tmp_path):
    from astrid.sdk.timeline._common import TimelineEditError
    from astrid.sdk.timeline.media_add import _with_local_dimensions

    broken = tmp_path / 'broken.mp4'
    broken.write_bytes(b'not a video')
    with pytest.raises(TimelineEditError):
        _with_local_dimensions({'media_type': 'video/mp4'}, broken)


def test_probeable_still_dimensions_are_unchanged(tmp_path):
    from PIL import Image

    from astrid.sdk.timeline.media_add import _with_local_dimensions

    source = tmp_path / 'picture.png'
    Image.new('RGB', (16, 12), 'red').save(source)
    assert _with_local_dimensions({'media_type': 'image/png'}, source) == {
        'media_type': 'image/png', 'width': 16, 'height': 12}


def test_audio_carries_no_resolution_and_is_left_alone(tmp_path):
    from astrid.sdk.timeline.media_add import _with_local_dimensions

    broken = tmp_path / 'clip.wav'
    broken.write_bytes(b'not audio')
    assert _with_local_dimensions(
        {'media_type': 'audio/wav', 'duration_seconds': 1.0}, broken) == {
        'media_type': 'audio/wav', 'duration_seconds': 1.0}

from astrid.sdk.remote import RemoteTimelines


def _resolver(rows):
    class Reader:
        def list_timelines(self, project, *, cursor=None, limit=50):
            return rows, None

    return RemoteTimelines(Reader())


def test_timeline_name_resolves_when_exactly_one_match_exists():
    result = _resolver([
        {"timeline_id": "01ABC", "slug": "keyframes-v1", "name": "Keyframes v1"},
    ]).resolve_scope("minkhole", "Keyframes v1")

    assert result.ok
    assert result.data["timeline_id"] == "01ABC"
    assert result.data["timeline_ref"] == "Keyframes v1"


def test_timeline_id_or_slug_takes_precedence_over_another_timeline_name():
    result = _resolver([
        {"timeline_id": "01ABC", "slug": "first", "name": "Second"},
        {"timeline_id": "01DEF", "slug": "second", "name": "Second timeline"},
    ]).resolve_scope("minkhole", "second")

    assert result.ok
    assert result.data["timeline_id"] == "01DEF"


def test_ambiguous_timeline_name_returns_conflict():
    result = _resolver([
        {"timeline_id": "01ABC", "name": "Shared"},
        {"timeline_id": "01DEF", "name": "Shared"},
    ]).resolve_scope("minkhole", "Shared")

    assert not result.ok
    assert result.error.code == "conflict"
    assert result.error.details["timeline_ids"] == ["01ABC", "01DEF"]

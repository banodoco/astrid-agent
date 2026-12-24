"""Focused source proofs for the optional ``rhythm`` pack — Plan 149 MOD-3.

The MOD-3 card selects the *second* occurrence and requires five behaviours plus a
named refusal, all on fixtures (the installed producer adapter lands after RS1):

1. silent analysis — no audible, guide or conditioning change;
2. source replacement — a replaced source re-analyses and its digest and frozen
   provenance change accordingly;
3. cache reuse under the analysis key — a second analysis of the same source
   returns the cached observation byte-identically, and the key is derived from
   the source digest and the resolved settings;
4. an unmodified soundtrack — the input audio bytes are never rewritten;
5. a drawn override that still matches survives re-analysis, in its own layer,
   and the ``match`` predicate alone governs retention.

It also proves the plan's boundary that a kick list is never reported as a beat
grid.
"""

from __future__ import annotations

import hashlib

import pytest

from astrid.packs.rhythm import overrides as ov
from astrid.packs.rhythm import producer as rh
from astrid.sdk import signals as sig

SAMPLE_RATE = 48_000
FRAMES = 48_000  # one second of 48 kHz audio
ONSETS = (3_000, 8_000, 17_000)  # the plan's V1 fixture kicks
SOUNDTRACK = b"\x00\x01\x02\x03audible"


def _pcm(seed: bytes) -> bytes:
    """Deterministic 16-bit decoded sample data of exactly ``FRAMES`` frames."""
    return (seed * (FRAMES * 2 // len(seed) + 1))[: FRAMES * 2]


def _fixture(
    *,
    seed: bytes = b"\x01\x02\x03",
    onsets: tuple[int, ...] = ONSETS,
    tempo_bpm: float | None = None,
) -> rh.DecodedFixture:
    return rh.DecodedFixture(
        pcm=_pcm(seed),
        frames=FRAMES,
        kick_onsets=tuple(onsets),
        sample_rate=SAMPLE_RATE,
        measured_tempo_bpm=tempo_bpm,
    )


def _authorization(
    fixture: rh.DecodedFixture, *, start: int = 0, end: int | None = None
) -> rh.Authorization:
    return rh.Authorization(
        ranges=(
            rh.AuthorizedRange(
                source_digest=rh.source_digest(fixture),
                start=start,
                end=FRAMES if end is None else end,
            ),
        )
    )


def _selection(
    fixture: rh.DecodedFixture, *, start: int = 0, end: int | None = None
) -> rh.Selection:
    return rh.Selection(
        source_digest=rh.source_digest(fixture),
        start=start,
        end=FRAMES if end is None else end,
    )


def _session(
    fixture: rh.DecodedFixture,
    *,
    settings: dict[str, object] | None = None,
    conditioning: tuple[rh.Conditioning, ...] = (),
) -> rh.Session:
    return rh.Session(
        fixture=fixture,
        authorization=_authorization(fixture),
        settings=settings,
        soundtrack=SOUNDTRACK,
        conditioning=conditioning,
    )


def _onsets(observation: rh.Observation) -> list[int]:
    return [event.at for event in observation.envelope.payload]


def test_analysis_is_silent_and_leaves_the_outputs_untouched() -> None:
    conditioning = (rh.Conditioning(name="audio_latent", digest="sha256:cond-0"),)
    session = _session(_fixture(), conditioning=conditioning)
    before = session.outputs_digest()

    observation = rh.analyze(session, _selection(session.fixture))

    assert session.outputs_digest() == before
    assert session.soundtrack == SOUNDTRACK
    assert session.conditioning == conditioning
    assert session.guide_tracks == ()
    assert _onsets(observation) == list(ONSETS)


def test_source_replacement_re_analyses_and_changes_the_frozen_provenance() -> None:
    original_fixture = _fixture(seed=b"\x01\x02\x03")
    session = _session(original_fixture)
    before = rh.analyze(session, _selection(original_fixture))

    replacement = _fixture(seed=b"\x09\x08\x07", onsets=(1_000, 2_000, 4_000, 6_000))
    swapped = session.with_source(replacement, _authorization(replacement))
    after = rh.analyze(swapped, _selection(replacement))

    assert rh.source_digest(replacement) != rh.source_digest(original_fixture)
    assert after.envelope.source.digest == rh.source_digest(replacement)
    assert after.analysis_key != before.analysis_key
    assert after.observation_digest != before.observation_digest
    assert after.envelope.made_by.settings["onset_count"] == 4
    assert after.envelope.made_by.settings != before.envelope.made_by.settings
    assert after.envelope.made_by.action == "rhythm.detect"
    # The replaced source is analysed afresh, and the session it came from keeps its observation.
    assert (swapped.analyses, swapped.cache_hits) == (1, 0)
    assert (session.analyses, session.cache_hits) == (1, 0)
    assert session.outputs_digest() == swapped.outputs_digest()


def test_a_second_analysis_reuses_the_cache_under_the_analysis_key() -> None:
    fixture = _fixture()
    session = _session(fixture)
    selection = _selection(fixture)

    first = rh.analyze(session, selection)
    second = rh.analyze(session, selection)

    assert (session.analyses, session.cache_hits) == (1, 1)
    assert second is first
    assert second.envelope.to_json() == first.envelope.to_json()
    assert second.observation_digest == first.observation_digest

    # The analysis key is derived from the source digest and the resolved settings.
    assert rh.analysis_key(session, selection) == first.analysis_key
    replaced = _fixture(seed=b"\x05")
    assert rh.analysis_key(_session(replaced), _selection(replaced)) != first.analysis_key

    # A changed setting is a different analysis key, so it is analysed and cached separately.
    gapped = _session(fixture, settings={"min_onset_gap": 10_000})
    gapped_observation = rh.analyze(gapped, selection)
    assert (gapped.analyses, gapped.cache_hits) == (1, 0)
    assert gapped_observation.analysis_key != first.analysis_key
    assert _onsets(gapped_observation) == [3_000, 17_000]


def test_the_input_audio_bytes_are_not_mutated() -> None:
    fixture = _fixture()
    decoded_input = fixture.pcm
    session = _session(fixture)

    rh.analyze(session, _selection(fixture))

    assert fixture.pcm == decoded_input
    assert session.soundtrack == SOUNDTRACK
    assert len(session.soundtrack) == len(SOUNDTRACK)
    assert hashlib.sha256(session.soundtrack).digest() == hashlib.sha256(SOUNDTRACK).digest()


def test_a_still_matching_drawn_override_survives_re_analysis_in_its_own_layer() -> None:
    fixture = _fixture()
    session = _session(fixture)
    selection = _selection(fixture)

    first = rh.analyze(session, selection)
    drawn = ov.OverrideLayer(
        signal=first.envelope.id,
        match=ov.Match.drawn_against(first.envelope),
        keys=(sig.CurveKey(at=3_000, value=1.0), sig.CurveKey(at=8_000, value=0.4)),
    )

    # Re-analysis of the same source keeps the layer, unchanged.
    again = rh.analyze(session, selection)
    assert ov.rematch((drawn,), again.envelope) == ov.Rematch(kept=(drawn,))

    # A song swap re-matches: the layer drawn on the old source is flagged, never dropped.
    replacement = _fixture(seed=b"\x09\x08", onsets=(1_500, 9_000))
    swapped = session.with_source(replacement, _authorization(replacement))
    after = rh.analyze(swapped, _selection(replacement))
    flagged = ov.rematch((drawn,), after.envelope)
    assert flagged.kept == ()
    assert flagged.flagged == (drawn,)
    assert flagged.flagged[0].keys == drawn.keys

    # The match predicate alone governs retention: a digest match with the wrong authority
    # is flagged.
    wrong_authority = ov.OverrideLayer(
        signal=after.envelope.id,
        match=ov.Match(
            time_authority="cfr_video_frames", source_digest=rh.source_digest(replacement)
        ),
        keys=drawn.keys,
    )
    redrawn = ov.OverrideLayer(
        signal=after.envelope.id,
        match=ov.Match.drawn_against(after.envelope),
        keys=drawn.keys,
    )
    assert ov.rematch((drawn, wrong_authority, redrawn), after.envelope) == ov.Rematch(
        kept=(redrawn,), flagged=(drawn, wrong_authority)
    )

    # The layer is separate from the analysed signal, and its wire shape is the contract's.
    assert "overrides" not in after.envelope.to_dict()
    assert drawn.to_dict() == {
        "signal": first.envelope.id,
        "match": {
            "time_authority": "decoded_audio",
            "source_digest": rh.source_digest(fixture),
        },
        "keys": [{"at": 3_000, "value": 1.0}, {"at": 8_000, "value": 0.4}],
    }


def test_unauthorized_out_of_range_and_empty_selections_are_refused_by_name() -> None:
    fixture = _fixture()
    session = _session(fixture)

    unauthorized = rh.Selection(source_digest="sha256:some-other-song", start=0, end=1_000)
    with pytest.raises(rh.RhythmRefusal) as unauthorized_error:
        rh.analyze(session, unauthorized)
    assert unauthorized_error.value.code == rh.SELECTION_NOT_AUTHORIZED
    assert unauthorized_error.value.fix

    narrow = rh.Session(
        fixture=fixture,
        authorization=_authorization(fixture, end=10_000),
        soundtrack=SOUNDTRACK,
    )
    with pytest.raises(rh.RhythmRefusal) as out_of_range_error:
        rh.analyze(narrow, _selection(fixture, start=0, end=20_000))
    assert out_of_range_error.value.code == rh.SELECTION_OUT_OF_RANGE

    with pytest.raises(rh.RhythmRefusal) as empty_error:
        rh.analyze(session, _selection(fixture, start=5_000, end=5_000))
    assert empty_error.value.code == rh.SELECTION_EMPTY

    with pytest.raises(rh.RhythmRefusal) as setting_error:
        rh.resolve_settings({"min_onset_gap": 0, "onset_floor": 0.5})
    assert setting_error.value.code == rh.UNKNOWN_SETTING
    assert "onset_floor" in setting_error.value.controls

    # A refused selection is never analysed and never cached.
    assert (session.analyses, session.cache_hits) == (0, 0)


def test_a_kick_list_is_not_reported_as_a_beat_grid() -> None:
    measured = _fixture(tempo_bpm=120.0)
    reported = rh.analyze(_session(measured), _selection(measured))
    assert reported.tempo_bpm == 120.0
    assert reported.phase is None

    plain_fixture = _fixture()
    plain = rh.analyze(_session(plain_fixture), _selection(plain_fixture))
    assert plain.envelope.kind == "events"
    assert plain.envelope.quantity == "kick_onset"
    assert plain.envelope.timing_uncertainty == sig.TIMING_UNCERTAINTY_UNKNOWN
    assert plain.envelope.time_authority == "decoded_audio"
    assert "grid" not in plain.envelope.to_dict()
    assert plain.tempo_bpm is None
    assert plain.phase is None

    with pytest.raises(rh.RhythmRefusal) as excinfo:
        rh.beat_grid(plain)
    assert excinfo.value.code == rh.GRID_NOT_REPORTED


def test_a_selection_declaring_another_source_is_refused_before_analysis() -> None:
    authorized = _fixture(seed=b"\x01\x02\x03")  # song A: the source the creator authorized
    loaded = _fixture(seed=b"\x09\x08\x07", onsets=(50, 1_000, 4_000))  # song B: the session audio
    session = rh.Session(
        fixture=loaded,
        authorization=_authorization(authorized),
        soundtrack=SOUNDTRACK,
    )

    # A selection that names authorized song A while the session holds song B.
    mismatched = rh.Selection(source_digest=rh.source_digest(authorized), start=0, end=FRAMES)
    with pytest.raises(rh.RhythmRefusal) as excinfo:
        rh.analyze(session, mismatched)

    assert excinfo.value.code == rh.SELECTION_SOURCE_MISMATCH
    assert excinfo.value.controls == (rh.source_digest(authorized), rh.source_digest(loaded))
    assert rh.source_digest(authorized) in str(excinfo.value)
    assert rh.source_digest(loaded) in str(excinfo.value)
    assert excinfo.value.fix

    # Refused before any read: nothing analysed, nothing cached, B's onset at 50 never stamped.
    assert (session.analyses, session.cache_hits) == (0, 0)
    assert session._cache == {}

    # The happy path is unchanged: a selection matching the session's own audio analyses.
    matching = rh.Session(
        fixture=loaded, authorization=_authorization(loaded), soundtrack=SOUNDTRACK
    )
    observation = rh.analyze(matching, _selection(loaded))
    assert observation.envelope.source.digest == rh.source_digest(loaded)
    assert _onsets(observation) == [50, 1_000, 4_000]
    assert (matching.analyses, matching.cache_hits) == (1, 0)


# ---------------------------------------------------------------------------
# T08 — a slip (moved source region, unchanged duration) reprojects
# ---------------------------------------------------------------------------


def test_t08_a_slipped_source_region_reprojects_without_a_duration_change() -> None:
    fixture = _fixture(onsets=(3_000, 8_000, 17_000, 24_000))
    session = _session(fixture)
    before = rh.analyze(session, _selection(fixture, start=0, end=24_000))
    # A slip moves the region; the duration is unchanged, so only the projection moves.
    slipped_selection = _selection(fixture, start=5_000, end=29_000)
    after = rh.analyze(session, slipped_selection)

    assert (slipped_selection.end - slipped_selection.start) == (24_000 - 0)
    assert _onsets(before) == [3_000, 8_000, 17_000]
    assert _onsets(after) == [8_000, 17_000, 24_000]  # reprojected against the moved region
    assert after.analysis_key != before.analysis_key
    assert (session.analyses, session.cache_hits) == (2, 0)

    # Coverage-aware reuse: the *same* slipped region is served from its frozen key.
    assert rh.analyze(session, slipped_selection) is after
    assert (session.analyses, session.cache_hits) == (2, 1)


# ---------------------------------------------------------------------------
# T18 — a producer removed after measurement leaves the observation inspectable
# ---------------------------------------------------------------------------


def test_t18_the_retained_observation_outlives_the_producer(monkeypatch) -> None:
    fixture = _fixture()
    observation = rh.analyze(_session(fixture), _selection(fixture))

    # Remove the producer's entry points; the retained observation must not depend on
    # them, and must stay fully inspectable.
    monkeypatch.delattr(rh, "analyze")
    monkeypatch.delattr(rh, "detect_kick_events")

    assert _onsets(observation) == list(ONSETS)
    assert observation.envelope.made_by.action == "rhythm.detect"
    assert observation.envelope.source.digest == rh.source_digest(fixture)
    assert observation.observation_digest.startswith("sha256:")
    assert observation.envelope.to_json()

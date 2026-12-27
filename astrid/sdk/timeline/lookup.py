"""Checkout: clocks, looking things up (cuts, clips, words), and reading the document's shots and cut groups."""
from __future__ import annotations

import difflib
import re
from typing import Any, Iterable, Mapping, Sequence

from astrid.core.timeline import moments as mo
from astrid.core.timeline.cuts import (
    occurrences_from_bundle,
    picture_cuts,
)
from astrid.sdk import timeline_intent as intent
from astrid.sdk.timeline._common import (
    AUDIO_KINDS,
    PARENT_SHOT,
    TIME_RE,
    WORD_ID_RE,
    TimelineEditError,
    TimelineSelectionError,
    _norm,
    _num,
    _r,
)
from astrid.sdk.timeline.doc import _row_start
from astrid.sdk.timeline.model import Clip, Cut, StepSequence, Voice, Word
from astrid.sdk.timeline.selection import Selection


class _LookupMixin:
    """Checkout: clocks, looking things up (cuts, clips, words), and reading the document's shots and cut groups."""

    # Initialized by Checkout.__init__.
    bundle: dict[str, Any]
    fps: float
    notes: list[str]

    # ---- clocks -----------------------------------------------------------
    def quantize(self, seconds: float) -> float:
        return _r(round(float(seconds) * self.fps) / self.fps)

    def time(self, when: Any) -> float:
        """Timeline seconds of anything you can point at, in the same grammar as ``--on`` and ``--at``:
        a number, ``"1:02"``/``"62.5s"``/``"@62.5"``, a moment (``'"It" in s02'``, ``after "Astrid"``,
        ``beat 2 after "Astrid"``, ``c04``, ``c41 +1.8s``, ``end of c30``/``c30.end``, ``end`` = the film's end),
        an address (``c41.mink``: where it starts), a word id (``n20b:20``), a Word or a Clip.
        Moments floor to their frame, as a clip placed on them would start."""
        if isinstance(when, bool):
            raise TimelineEditError("a time cannot be a boolean")
        if isinstance(when, (int, float)):
            return float(when)
        if isinstance(when, Word):
            return when.start
        if isinstance(when, Clip):
            return when.start
        if isinstance(when, mo.Moment):
            when = mo.format_moment(when)
        text = str(when).strip()
        match = TIME_RE.match(text)
        if match:
            minutes = int(match.group(1) or 0)
            return minutes * 60 + float(match.group(2))
        if WORD_ID_RE.match(text):
            return self.word(text).start
        from astrid.sdk import timeline_address as ta

        try:
            target = ta.resolve(self, text, prefer="time")
        except ta.AddressError as exc:
            raise TimelineEditError(str(exc)) from None
        if target.kind == "range":
            raise TimelineEditError(f"{text!r} is a range ({target.start:.3f}–{target.end:.3f} s); a time is one moment")
        return float(target.start)

    def frame(self, seconds: Any) -> int:
        return int(round(self.time(seconds) * self.fps))

    def to_shot_seconds(self, shot_id: str, seconds: float) -> float:
        return _r(float(seconds) - self._shot_start(shot_id))

    # ---- look things up ---------------------------------------------------
    @property
    def duration(self) -> float:
        return _r(max((c.end for c in self.cuts), default=0.0))

    @property
    def cuts(self) -> Selection:
        """Every cut, in order (a Selection: ``tl.cuts(chapter="02")``, ``tl.cuts["c08"]``)."""
        return Selection((Cut(self, raw) for raw in picture_cuts(occurrences_from_bundle(self.bundle), fps=self.fps)),
                         kind="cut", tl=self)

    def cut(self, selector: Any) -> Cut:
        """A cut by number (1-based, as show prints), ``"@62.5"``/``"1:02"`` (the cut on screen then), or picture clip id."""
        cuts = self.cuts
        if isinstance(selector, int) or (isinstance(selector, str) and selector.strip().isdigit()):
            n = int(selector)
            if not 1 <= n <= len(cuts):
                raise TimelineEditError(f"cut {n} does not exist; this timeline has cuts 1–{len(cuts)}")
            return cuts[n - 1]
        text = str(selector).strip()
        if mo.CUT_ID_RE.match(text.lower()):
            text = self._cut_id(text) or text  # c1 is c01
            group = next((g for g in self._cut_groups() if g["id"] == text.lower()), None)
            if group is None:
                ids = [g["id"] for g in self._cut_groups()]
                raise TimelineEditError(f"no cut {text}; cuts are {', '.join(ids) or 'not named in this timeline'}")
            if group["picture"] is not None:
                for cut in cuts:
                    if any(step.data is group["picture"].data for step in cut.steps):
                        return cut
        if TIME_RE.match(text) or isinstance(selector, float):
            t = self.time(selector if not isinstance(selector, float) else selector)
            for cut in cuts:
                if cut.start - 1e-6 <= t < cut.end - 1e-6:
                    return cut
            raise TimelineEditError(f"no cut is on screen at {t:.3f} s (the timeline is {self.duration:.3f} s)")
        for cut in cuts:
            if any(c.id == text or c.id.startswith(text) for c in cut.steps):
                return cut
        raise TimelineEditError(f"no cut matches {selector!r}; pass 1–{len(cuts)}, a time like '1:02' or a picture clip id")

    @property
    def clips(self) -> Selection:
        """Every clip, in timeline order (a Selection). Call it to filter: ``tl.clips(role="label")``,
        ``tl.clips(chapter="02", element="am-type")``, ``tl.clips("cut=c1 track=sprite")``. ``tl.clips()`` is all."""
        rows = sorted(self.bundle.get("placements") or [], key=_row_start)
        pool = [Clip(self, str(row.get("shot_id")), c, occurrence=row)
                for row in rows for c in self._internal(str(row.get("shot_id")))["clips"]]
        pool += [Clip(self, PARENT_SHOT, c) for c in self._parent_clips()]
        return Selection(sorted(pool, key=lambda c: (c.start, c.id)), kind="clip", tl=self)

    def clip(self, query: str, *, cut: Any = None, near: Any = None) -> Clip:
        """One clip by id (or prefix), asset key, element id or on-screen text.

        If several match, ``near=`` (a word or time) picks the one on screen closest to it,
        ``cut=`` restricts to one cut; otherwise the error lists the choices.
        """
        if isinstance(query, str) and cut is None and near is None:
            # one address, everywhere: c41.mink, a carried alias (c30.cover), a layer name, an asset key, …
            from astrid.sdk.timeline_address import candidates

            found = [t for t in candidates(self, query, prefer="thing") if t.kind == "clip"]
            if len(found) == 1:
                return found[0].clip
            if len(found) > 1:
                listing = "\n  ".join(str(t) for t in found[:12]) + (f"\n  … {len(found) - 12} more" if len(found) > 12 else "")
                raise TimelineEditError(f"{query!r} matches {len(found)} clips; name one:\n  {listing}")
        pool = self.cut(cut).clips if cut is not None else self.clips()
        if near is not None:
            point = self.time(near)
            try:
                return self._pick(pool, query, where="the timeline")
            except TimelineEditError:
                matches = [c for c in pool if self._matches(c, query)]
                if not matches:
                    raise
                return min(matches, key=lambda c: (0 if c.start - 1e-6 <= point < c.end else 1, abs(c.start - point)))
        return self._pick(pool, query, where=f"cut {cut}" if cut is not None else "the timeline")

    def track(self, track: str, *, above: str | None = None, kind: str = "visual"):
        """Select or create a parent output track, optionally placing it above another track."""
        from astrid.core.timeline.track_appearance import (
            label_track_with_id,
            stamp_new_track_appearance,
        )
        if not isinstance(track, str) or not track.strip():
            raise TimelineEditError("track requires a nonempty ID")
        track = track.strip()
        tracks = self._parent_track_list()
        if tracks is None:
            tracks = []
        if above is not None:
            if not isinstance(above, str) or not any(str(item.get("id")) == above for item in tracks):
                raise TimelineEditError(f"no parent track {above!r}")
            if above == track:
                raise TimelineEditError("a track cannot be placed above itself")
        row = next((item for item in tracks if str(item.get("id")) == track), None)
        if row is None:
            if kind not in {"visual", "audio"}:
                raise TimelineEditError("track kind must be 'visual' or 'audio'")
            # The timeline schema requires a label; a new track is labelled with its id.
            row = label_track_with_id({"id": track, "kind": kind})
            stamp_new_track_appearance(row)
            command = getattr(self, "command", None)
            if callable(command):
                command({"schema_version": 1, "op": "track.create", "version": "1",
                         "select": "parent", "args": {"row": row}, "intent": {}},
                        label="Create track")
                tracks = self._parent_track_list(create=True) or []
                row = next(item for item in tracks if str(item.get("id")) == track)
            else:
                tracks = self._parent_track_list(create=True)
                tracks.append(row)
        if above is not None:
            tracks[:] = [item for item in tracks if str(item.get("id")) != track]
            index = next(i for i, item in enumerate(tracks) if str(item.get("id")) == above)
            tracks.insert(index, row)
        from astrid.sdk.timeline.model import _TrackRef

        return _TrackRef(self, track, row)

    def _place_new_visual_track_on_top(self, track: str) -> None:
        """Put a visual track that an add is about to create above the top visual track, so the added
        content paints over the picture. An existing track keeps its place; with no visual track yet, nothing moves."""
        tracks = self._parent_track_list() or []
        top = next((str(row.get("id")) for row in tracks if row.get("kind") == "visual"), None)
        if top is not None and not any(str(row.get("id")) == track for row in tracks):
            self.track(track, above=top)

    def _status_occurrence(self, occurrence: str) -> dict[str, Any]:
        rows = [row for row in self.bundle.get("placements", []) if row.get("occurrence_id") == occurrence]
        if len(rows) != 1:
            raise TimelineEditError(f"expected one shot occurrence with ID {occurrence!r}, found {len(rows)}")
        return rows[0]

    def set_shot_status(self, occurrence: str, status: str | None) -> None:
        """Set one placed shot's status by occurrence ID. None restores inheritance."""
        from ._status import validate_status, write_status

        row = self._status_occurrence(occurrence)
        if status is not None:
            validate_status(self.bundle, status)
        write_status(row, status)

    def set_track_status(self, track: str, status: str | None, *, occurrence: str | None = None) -> None:
        """Set an existing parent track or a track inside the named shot occurrence."""
        from ._status import validate_status, write_status

        if occurrence is None:
            tracks = self._parent_track_list() or []
        else:
            shot = self._status_occurrence(occurrence)["shot_id"]
            tracks = self.bundle["shots"][shot]["internal_timeline"].get("tracks", [])
        rows = [row for row in tracks if row.get("id") == track]
        if len(rows) != 1:
            raise TimelineEditError(f"expected one track with ID {track!r}, found {len(rows)}")
        if status is not None:
            validate_status(self.bundle, status)
        write_status(rows[0], status)

    def _place_new_shot_track_on_top(self, shot_id: str, track: str) -> None:
        """Move a visual track just created inside a shot above the shot's top visual track. Visual tracks
        render in reversed array order, and track.create appends, so without this a take added on a new
        shot track is drawn under the shot's own picture."""
        tracks = self._internal(shot_id).get("tracks") or []
        row = next((item for item in tracks if str(item.get("id")) == track), None)
        if row is None:
            return
        top = next((i for i, item in enumerate(tracks) if item.get("kind") == "visual" and item is not row), None)
        if top is None or tracks.index(row) < top:
            return
        tracks.remove(row)
        tracks.insert(top, row)

    def _matches(self, c: Clip, query: str) -> bool:
        text = str(query).strip()
        return (c.id == text or c.address == text or c.layer_name == text or c.id.startswith(text) or (c.asset or "").lower() == text.lower()
                or c.element == text or bool(c.text and _norm(text) in _norm(c.text)))

    @property
    def words(self) -> Selection:
        """Every spoken word, timeline seconds, with a stable id ``<segment>:<index>`` (a Selection:
        ``tl.words(between=(a, b))``, ``tl.words(text="viral")``)."""
        return Selection(self._word_list(), kind="word", tl=self)

    def _word_list(self) -> list[Word]:
        """Every spoken word in parent time, through the shared projection (stored transcripts first,
        clip-local words for media that has none)."""
        from astrid.sdk.timeline.words import as_words, project_words

        return as_words(project_words(self.bundle, self._stored_transcripts(), "parent"))

    def _stored_transcripts(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Stored media transcripts for this timeline's audio media, read once per media set.

        A detached checkout (no client) reads none and projects clip-local words only. A failed
        read is noted and falls back the same way, so a timeline view never breaks on the store.
        """
        from astrid.sdk.timeline.words import load_timeline_transcripts, timeline_media_ids

        retained = getattr(self, "_reflow_transcripts", None)
        if retained is not None:
            return retained
        client, project = getattr(self, "_scene_client", None), getattr(self, "_scene_project", None)
        if client is None or not project:
            return {}
        key = (project, str(self.bundle.get("project_id") or ""), tuple(timeline_media_ids(self.bundle)))
        cache = getattr(self, "_transcript_cache", None)
        if cache is not None and cache[0] == key:
            return cache[1]
        issues: list[str] = []
        try:
            loaded = load_timeline_transcripts(client, project, self.bundle, issues=issues)
        except Exception as exc:  # noqa: BLE001 - a read failure must not hide the clip-local words
            self.notes.append(f"stored transcripts unavailable ({exc}); showing clip-local words")
            loaded = {}
        self.notes.extend(issues)  # a pin that cannot be loaded is said, not silently dropped
        self._transcript_cache = (key, loaded)
        return loaded

    def word(self, query: str, *, n: int | None = None, after: Any = None, near: Any = None) -> Word:
        """A word by text (``"viral"``, a phrase ``"Hugging Face"``) or id (``"n20b:20"``).

        If the text is spoken more than once, pass ``n=`` (1-based), ``after=`` or ``near=``
        (times or words); the error lists every occurrence with its id and time.
        """
        words = self.words()
        query = str(query).strip()
        if WORD_ID_RE.match(query):
            for w in words:
                if w.id == query:
                    return w
        parts = [_norm(p) for p in query.split() if _norm(p)]
        if not parts:
            raise TimelineEditError("name a word, e.g. tl.word('viral')")
        hits = [w for i, w in enumerate(words)
                if _norm(w.text) == parts[0]
                and all(i + k < len(words) and _norm(words[i + k].text) == p for k, p in enumerate(parts[1:], 1))]
        if after is not None:
            limit = self.time(after)
            hits = [w for w in hits if w.start >= limit - 1e-6]
        if near is not None:
            point = self.time(near)
            hits.sort(key=lambda w: abs(w.start - point))
            hits = hits[:1]
        if not hits:
            vocab = sorted({w.text for w in words})
            close = difflib.get_close_matches(query, vocab, n=5)
            raise TimelineEditError(f"nobody says {query!r} in this timeline" + (f"; did you mean {', '.join(map(repr, close))}?" if close else ""))
        if n is not None:
            if not 1 <= n <= len(hits):
                raise TimelineEditError(f"{query!r} is spoken {len(hits)} time(s); n must be 1–{len(hits)}")
            return hits[n - 1]
        if len(hits) > 1:
            listing = " · ".join(f"n={i} {w.start:.2f} s [{w.id}] cut {self._cut_at(w.start)}" for i, w in enumerate(hits, 1))
            raise TimelineEditError(f"{query!r} is spoken {len(hits)} times: {listing}. Pass n=, after= or the id.")
        return hits[0]

    def voice(self, segment: str) -> Voice:
        return Voice(self, segment)

    def at(self, when: Any) -> dict[str, Any]:
        """What is on screen and being said at a time: the cut, its clips there, and the words around."""
        t = self.time(when)
        cut = self.cut(f"@{t}")
        showing = [c for c in cut.clips if c.start - 1e-6 <= t < c.end - 1e-6]
        said = [w for w in self.words() if w.end >= t - 1.0 and w.start <= t + 1.0]
        speaking = next((w for w in self.words() if w.start - 1e-6 <= t <= w.end + 1e-6), None)
        return {"time": t, "cut": cut, "showing": showing, "speaking": speaking, "words_around": said}

    def sequence(self, address: Any) -> "StepSequence":
        """The sequence a step belongs to (``tl.sequence("c17.rt-01")``), or by its id (``"c17-seq0"``)."""
        text = str(address)
        if any((intent.sequence(c.data) or ("",))[0] == text for c in self.clips()):
            return StepSequence(self, text)
        clip = address if isinstance(address, Clip) else self.clip(text)
        tag = intent.sequence(clip.data)
        if tag is None:
            raise TimelineEditError(f"{clip.address} is not a step of a sequence")
        return StepSequence(self, tag[0])

    def find(self, query: str | None = None, *, text: str | None = None, asset: str | None = None) -> list[Any]:
        """What you hear or see → addresses and times (``timelines find``): ``tl.find("the conclusion")``."""
        from astrid.sdk.timeline_address import find

        return find(self, query, text=text, asset=asset)

    def cut_count(self) -> str:
        """One way to count cuts everywhere: the named cuts (what you address), and the pictures if a
        sequence (a time-lapse) shows several pictures in one cut."""
        named, cuts = len(self._cut_groups()), self.cuts
        pictures = len(cuts)
        if not named or pictures == named:
            return f"{named} cuts" if named else f"{pictures} cuts"
        ids = [intent.cut_of(c.picture.data) if c.picture else None for c in cuts]
        unnamed = sum(1 for i in ids if not i)
        steps = pictures - unnamed - len({i for i in ids if i})
        why = " · ".join(x for x in (f"{steps} more from sequence steps" if steps else "",
                                     f"{unnamed} without a cut id" if unnamed else "") if x)
        return f"{named} cuts ({pictures} pictures" + (f": {why})" if why else ")")

    def _cut_on_screen(self, t: float) -> str | None:
        """The cut id on screen at ``t`` (None when the timeline names no cuts)."""
        spans = sorted(((lo, hi if hi is not None else self.duration, cid) for cid, (lo, hi) in self._cut_spans().items()))
        return next((cid for lo, hi, cid in reversed(spans) if lo - 1e-6 <= t < hi - 1e-6), None)

    def _cut_clips(self, cut_id: str) -> list[Clip]:
        """Every clip of a cut, orphans included (an orphaned cut is not in the cut list until re-homed)."""
        return [c for c in self.clips() if intent.cut_of(c.data) == cut_id]

    def cut_picture(self, cut_id: str) -> Clip | None:
        """A cut's picture (its first bed clip), for live and orphaned cuts alike."""
        beds = sorted((c for c in self._cut_clips(cut_id) if c.track == "plate" and not c.is_audio), key=lambda c: (c.start, c.id))
        return beds[0] if beds else None

    def _cut_id(self, text: str) -> str | None:
        """The cut id as the sheet prints it: ``c1`` and ``c001`` are ``c01``; None when there is no such cut."""
        m = re.fullmatch(r"c0*(\d+)([a-z]?)", str(text).strip().lower())
        if not m:
            return None
        ids = [g["id"] for g in self._cut_groups()] + [cid for cid in {intent.cut_of(c.data) for c in self.clips()} if cid]
        if str(text).strip().lower() in ids:
            return str(text).strip().lower()
        return next((cid for cid in ids if (mm := re.fullmatch(r"c0*(\d+)([a-z]?)", cid))
                     and (mm.group(1), mm.group(2)) == (m.group(1), m.group(2))), None)

    def _no_cut(self, cut_id: str) -> str:
        ids = [g["id"] for g in self._cut_groups()]
        plain = [c for c in ids if re.fullmatch(r"c\d+", c)]
        extra = [c for c in ids if c not in plain]
        span = (f"{plain[0]}…{plain[-1]}" if len(plain) > 1 else ", ".join(plain)) + (f" (+ {', '.join(extra)})" if extra else "")
        return f"no cut {cut_id}; cuts are {span or 'not named in this timeline'}"

    def _cut_spans(self, skip: Iterable[Any] = (), *, by_occurrence: bool = False) -> dict[Any, tuple[float, float | None]]:
        """``{cut id: (start, end)}``: a cut runs from its start to the next cut's start (end None: the last).
        Cuts in ``skip`` (orphans) don't end the cut before them. With ``by_occurrence`` the keys are the
        groups' keys ``(cut id, shot id)``: each occurrence of a repeated cut has its own span."""
        skip = set(skip) | set(getattr(self, "_orphan_cuts", set()) or ())
        groups = [g for g in self._cut_groups(by_occurrence=by_occurrence) if g["id"] not in skip and g["key"] not in skip]
        return {(g["key"] if by_occurrence else g["id"]):
                (g["start"], groups[k + 1]["start"] if k + 1 < len(groups) else None) for k, g in enumerate(groups)}

    def _cut_groups(self, *, by_occurrence: bool = False) -> list[dict[str, Any]]:
        """Clips grouped by cut id, in time order; each group's picture is its bed clip (first step).

        Each group has a ``key``: ``(cut id, None)``. With ``by_occurrence``, a repeated shot (its copies share their
        clip ids, so one picture clip id sits in more than one shot) splits its cut id into one group per shot, keyed
        ``(cut id, shot id)``, so every occurrence has its own picture, start and span. A picture cut at a chapter wall
        keeps its cut id in two shots but has distinct piece ids, so it stays one group. A clip of a split cut in a
        shot without its picture joins the occurrence whose picture starts last before it."""
        groups: dict[str, list[Clip]] = {}
        for clip in self.clips():
            cid = intent.cut_of(clip.data)
            if cid:
                groups.setdefault(cid, []).append(clip)
        out = []
        for cid, clips in groups.items():
            beds = sorted((c for c in clips if c.track == "plate" and not c.is_audio), key=lambda c: (c.start, c.id))
            first_bed: dict[str, Clip] = {}  # each shot's picture: its first bed clip
            shots_of_bed: dict[str, set[str]] = {}  # a bed clip id -> the shots it sits in
            for bed in beds:
                first_bed.setdefault(bed.shot_id, bed)
                shots_of_bed.setdefault(bed.id, set()).add(bed.shot_id)
            repeated = by_occurrence and any(len(shots) > 1 for shots in shots_of_bed.values())
            if repeated:
                parts: dict[str | None, list[Clip]] = {shot: [] for shot in first_bed}
                pictures = sorted(first_bed.values(), key=lambda c: (c.start, c.id))
                for clip in clips:
                    if clip.shot_id in first_bed:
                        parts[clip.shot_id].append(clip)
                    else:
                        before = [p for p in pictures if p.start <= clip.start + 1e-6]
                        parts[(before[-1] if before else pictures[0]).shot_id].append(clip)
                split = [(shot, members, first_bed[shot]) for shot, members in parts.items()]
            else:
                split = [(None, clips, beds[0] if beds else None)]
            for shot, members, picture in split:
                if all(intent.orphan(c.data) for c in members):
                    continue  # a cut kept only as orphans is not a cut until it is re-homed
                out.append({"id": cid, "key": (cid, shot), "clips": members, "picture": picture,
                            "start": picture.start if picture is not None else min(c.start for c in members)})
        return sorted(out, key=lambda g: (g["start"], g["id"], g["key"][1] or ""))

    def _is_picture(self, clip: "Clip") -> bool:
        cut = intent.cut_of(clip.data)
        if not cut or clip.track != "plate" or clip.is_audio:
            return False
        seq = intent.sequence(clip.data)
        if seq is not None and seq[1] > 0:
            return False
        beds = [c for c in self.clips(shot=clip.shot_id) if intent.cut_of(c.data) == cut and c.track == "plate" and not c.is_audio]
        return bool(beds) and min(beds, key=lambda c: (c.start, c.id)).data is clip.data

    # ---- internals ----------------------------------------------------------
    def _shot_ids(self) -> list[str]:
        rows = sorted(self.bundle.get("placements") or [], key=lambda r: _row_start(r))
        return [str(r.get("shot_id")) for r in rows]

    def _row(self, shot_id: str) -> dict[str, Any]:
        for row in self.bundle.get("placements") or []:
            if str(row.get("shot_id")) == shot_id:
                return row
        raise TimelineEditError(f"no shot {shot_id!r} is placed in this timeline")

    def _parent_clip_list(self) -> list[dict[str, Any]] | None:
        """The parent composition's clip list, or None when the parent has none. The parent may mirror its
        clips in ``config.clips`` (the App writes both). The two keys are made ONE list here, so an edit or a
        shift can never reach one and miss the other; two lists that differ are refused, as ``flatten`` does."""
        parent = self.bundle.get("parent")
        if not isinstance(parent, dict):
            return None
        config = parent.get("config")
        mirror = config.get("clips") if isinstance(config, dict) else None
        own = parent.get("clips")
        if own and mirror and own is not mirror and own != mirror:
            raise TimelineEditError("the parent holds two different clip lists (clips and config.clips)")
        chosen = own or mirror
        if not isinstance(chosen, list):
            return None
        parent["clips"] = chosen
        if isinstance(mirror, list) and isinstance(config, dict):  # a list mirror exists only under a dict config
            config["clips"] = chosen
        return chosen

    def _parent_clips(self) -> list[dict[str, Any]]:
        """The parent composition's own clips (what media dropped on an empty timeline becomes): they sit
        directly on the parent, timeline-absolute, with no shot."""
        return [c for c in self._parent_clip_list() or [] if isinstance(c, dict)]

    def _parent_track_list(self, *, create: bool = False) -> list[dict[str, Any]] | None:
        parent = self.bundle.get("parent")
        if not isinstance(parent, dict):
            if not create:
                return None
            parent = self.bundle.setdefault("parent", {})
        config = parent.get("config")
        own = parent.get("tracks")
        mirror = config.get("tracks") if isinstance(config, dict) else None
        if own and mirror and own is not mirror and own != mirror:
            raise TimelineEditError("the parent holds two different track lists (tracks and config.tracks)")
        tracks = own or mirror
        if not isinstance(tracks, list) and create:
            if not isinstance(config, dict):
                config = parent.setdefault("config", {})
            tracks = config.setdefault("tracks", [])
        if not isinstance(tracks, list):
            return None
        if "tracks" in parent:
            parent["tracks"] = tracks
        if isinstance(config, dict) and isinstance(config.get("tracks"), list):
            config["tracks"] = tracks
        return tracks

    def _shot_start(self, shot_id: str) -> float:
        if shot_id == PARENT_SHOT:
            return 0.0
        return _row_start(self._row(shot_id)) / 1000.0

    def _shot_length(self, shot_id: str) -> float:
        if shot_id == PARENT_SHOT:
            return float("inf")  # the parent has no shot edge to cut a clip off at
        return _num(self._row(shot_id).get("duration_ms")) / 1000.0

    def _shot_id(self, shot: Any) -> str:
        ids = self._shot_ids()
        if isinstance(shot, int) or (isinstance(shot, str) and shot.isdigit()):
            n = int(shot)
            if not 1 <= n <= len(ids):
                raise TimelineEditError(f"shot {n} does not exist; shots are 1–{len(ids)}")
            return ids[n - 1]
        text = str(shot)
        for sid in ids:
            name = str(((self.bundle["shots"].get(sid) or {}).get("payload") or {}).get("name") or "")
            if sid == text or sid.endswith(text) or _norm(name) == _norm(text) or _norm(text) in _norm(name):
                return sid
        raise TimelineEditError(f"no shot matches {shot!r}; shots: " + ", ".join(ids))

    def _internal(self, shot_id: str) -> dict[str, Any]:
        if shot_id == PARENT_SHOT:  # the parent composition plays the part of a shot that starts at 0
            self._parent_clip_list()
            parent = self.bundle.setdefault("parent", {})
            parent.setdefault("clips", [])
            return parent
        shot = self.bundle["shots"][shot_id]
        internal = shot.setdefault("internal_timeline", {})
        internal.setdefault("clips", [])
        return internal

    def _track_kind(self, shot_id: str, track: str) -> str:
        internal = self._internal(shot_id)
        tracks = self._parent_track_list() if shot_id == PARENT_SHOT else internal.get("tracks")
        for t in tracks or []:
            if str(t.get("id")) == track:
                return str(t.get("kind") or "").lower()
        return ""

    def _is_audio(self, shot_id: str, clip: Mapping[str, Any]) -> bool:
        track = str(clip.get("track") or "")
        return self._track_kind(shot_id, track) in AUDIO_KINDS or track in AUDIO_KINDS

    def _shot_at(self, t: float) -> str:
        for sid in self._shot_ids():
            row = self._row(sid)
            start = _row_start(row) / 1000.0
            if start - 1e-6 <= t < start + _num(row.get("duration_ms")) / 1000.0 - 1e-6:
                return sid
        message = f"{t:.3f} s is outside every shot (the timeline is {self.duration:.3f} s)"
        has_parent_clips = False
        if self._shot_ids():
            try:
                has_parent_clips = bool(self._parent_clips())
            except TimelineEditError:
                has_parent_clips = False
        if not self._shot_ids() or has_parent_clips:
            message += ("; use the parent-level route instead: t.add(...) inside "
                        "Timeline.commit(fn) adds a clip outside shots, and several rows "
                        "can be batched in one tl.commit(fn)")
        raise TimelineEditError(message)

    def _cut_at(self, t: float) -> int | str:
        for cut in self.cuts:
            if cut.start - 1e-6 <= t < cut.end - 1e-6:
                return cut.n
        return "-"

    def _as_word(self, when: Any) -> Word | None:
        if isinstance(when, Word):
            return when
        if isinstance(when, str) and not TIME_RE.match(when.strip()):
            return self.word(when)
        return None

    def _pick(self, pool: Sequence[Clip], query: str, *, where: str) -> Clip:
        text = str(query).strip()
        tiers = [
            [c for c in pool if c.id == text or c.address == text],
            [c for c in pool if c.layer_name == text],
            [c for c in pool if c.id.startswith(text + "-") or c.id.startswith(text)],
            [c for c in pool if (c.asset or "").lower() == text.lower()],
            [c for c in pool if c.element == text],
            [c for c in pool if c.text and _norm(text) in _norm(c.text)],
        ]
        for hits in tiers:
            unique = list({id(c.data): c for c in hits}.values())
            if len(unique) == 1:
                return unique[0]
            if len(unique) > 1:
                listing = "\n  ".join(f"{c.address:<18} {c.element:<14} {c.start:7.3f}–{c.end:.3f} s" for c in unique[:12])
                more = f"\n  … {len(unique) - 12} more" if len(unique) > 12 else ""
                candidates = [{"id": c.address, "track": c.data.get("track"),
                               "start": c.start, "end": c.end} for c in unique[:12]]
                error = TimelineSelectionError(text, candidates, len(unique))
                error.detail = f"{error.detail} {listing}{more}"
                error.presentation["detail"] = error.detail
                error.details["detail"] = error.detail
                raise error
        raise TimelineEditError(f"no clip in {where} matches {text!r} (by id, asset, element or text); "
                                f"list them with tl.clips() or `timelines show --as script`")

    def _new_id(self, element: str) -> str:
        existing = {c.id for c in self.clips()}
        k = 1
        while f"{element}-{k:02d}" in existing:
            k += 1
        return f"{element}-{k:02d}"

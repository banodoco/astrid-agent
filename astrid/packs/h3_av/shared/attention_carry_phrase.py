"""MMH3Tools' Carry and Phrase attention, declared as the broker's own ``pull``.

Plan 151 ``OH3-3``. Upstream: ``ckinpdx/ComfyUI-MMH3Tools`` @ ``b37370ac``, read
from ``mmh3tools/nodes_phrase_attention.py``,
``mmh3tools/nodes_carry_attention.py`` and ``mmh3tools/nodes_attention_share.py``.

Both nodes bias attention the same way, and it is the one verb the broker calls
``pull``: each writes an additive logit over a span of the *packed sequence* and
rides it into the attention call as the ``mask`` argument —

    ``row = zeros([1, rows]); row[:, a:b] = value; mask = row if mask is None else mask + row``

— so a ``value`` on the keys ``a..b`` multiplies their share of every query
row's attention by ``e ** value`` before it renormalises. Phrase biases the
phrase's tokens in the prompt segment; Carry biases the carried frames of the
looping sampler's chunk, the reference image/audio rows and the guide rows. That
is a bias on the scores, never a redistribution of mass, so neither node can
ever be a ``share``: this module declares both as ``pull`` terms and lets the
broker sum them.

Chaining is the sum. MMH3Tools chains by holding the previous override and
calling it with the composed mask (``docs/phrase-attention.md``: "It stacks with
Phrase Attention in either order"), which is exactly what the broker's
:func:`astrid.packs.h3_av.shared.attention_broker.compose` does with stacked
pulls — one ``math.fsum`` over the declared amounts, independent of the order the
pack declared them in. Nothing here re-implements that sum, and nothing here
adds a rule to the broker.

The pack owns its own gates, exactly as the pinned override does: ``blocks``
limits the DiT blocks and, for Carry, ``start_percent``/``end_percent`` limit the
sampling steps. A step outside a gate declares nothing, which the broker reads as
a no-op.

Out of scope, and refused by name rather than dropped silently:

* the **looping sampler** (``nodes_looping_sampler.py``) writes per-chunk
  ``noise_mask``/``denoise_mask`` state, which is not a write on the canonical
  ``attention`` resource — see :func:`refuse_looping_sampler`, and its per-chunk
  bias schedule with it;
* Phrase's ``value_scale`` multiplies the phrase rows' *values*, not their
  scores, so it is not a pull and is refused by name.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, NoReturn, Sequence

from .attention_broker import REMEDY, AttentionTerm
from .errors import PreparationError

__all__ = [
    'BROKER_KEY',
    'CONTROL_CARRY',
    'CONTROL_PHRASE',
    'LOOPING_CONTROL',
    'MODE',
    'CarryAttention',
    'PhraseAttention',
    'PackedSegments',
    'block_indices',
    'common_ends',
    'phrase_anchor',
    'refuse_looping_sampler',
]

#: The slot the host publishes the broker on; a pack is handed the object and
#: never has to name a host module.
BROKER_KEY = 'attention_broker'

#: The one verb these nodes use. MMH3Tools biases scores; it never redistributes
#: mass, so every term below is a ``pull`` and no ``share`` is ever declared.
MODE = 'pull'

#: The control ids these declarations carry onto the canonical ``attention``
#: resource, one per MMH3Tools node.
CONTROL_CARRY = 'mmh3.carry'
CONTROL_PHRASE = 'mmh3.phrase'

#: The looping sampler's own control id, named here only for its refusal.
LOOPING_CONTROL = 'mmh3.looping_sampler'


def _refuse(subject: str, detail: str) -> NoReturn:
    """Refuse one declaration by name, with the contract's one remedy."""
    raise PreparationError(f'{subject}: {detail}; {REMEDY}')


@dataclass(frozen=True)
class PackedSegments:
    """The packed sequence a pack reads: rows by kind, and the model's signature.

    Exactly the object MMH3Tools reads off ``transformer_options``: ``segments``
    is the ordered ``(start, end, kind)`` list and ``signature`` is
    ``(text_len, latent_t, lat_h, lat_w, audio_t)``. This is the pack's *view* of
    the layout, not the host's packed layout — a pack reads the rows it is handed
    and never rebuilds one.
    """

    seq_len: int
    segments: tuple[tuple[int, int, str], ...]
    signature: tuple[int, int, int, int, int]

    def __post_init__(self) -> None:
        if isinstance(self.seq_len, bool) or not isinstance(self.seq_len, int) or self.seq_len < 1:
            _refuse('packed segments', f'{self.seq_len!r} is not a positive row count')
        segments: list[tuple[int, int, str]] = []
        for segment in self.segments:
            if len(segment) != 3:
                _refuse('packed segments', f'{segment!r} is not a (start, end, kind) segment')
            start, end, kind = segment
            if not isinstance(kind, str) or not kind:
                _refuse('packed segments', 'every segment needs a kind')
            if isinstance(start, bool) or isinstance(end, bool) \
                    or not isinstance(start, int) or not isinstance(end, int) \
                    or not 0 <= start < end <= self.seq_len:
                _refuse('packed segments', f'segment {kind!r} is not rows of a {self.seq_len}-row layout')
            segments.append((start, end, kind))
        signature = tuple(self.signature)
        if len(signature) != 5 or any(isinstance(value, bool) or not isinstance(value, int) or value < 0
                                      for value in signature):
            _refuse('packed segments', f'signature {self.signature!r} is not five row counts')
        if signature[1] < 1:
            _refuse('packed segments', 'a layout whose video segment holds no latent is not packed')
        object.__setattr__(self, 'segments', tuple(segments))
        object.__setattr__(self, 'signature', signature)

    def first(self, kind: str) -> tuple[int, int]:
        """The rows of the first ``kind`` segment, as MMH3Tools' ``next(...)`` reads them."""
        for start, end, name in self.segments:
            if name == kind:
                return start, end
        _refuse('packed segments', f'the layout exposes no {kind!r} segment')

    def rows(self, kind: str) -> tuple[int, ...]:
        """Every row of every ``kind`` segment, in layout order."""
        return tuple(row for start, end, name in self.segments if name == kind
                     for row in range(start, end))

    def rows_per_latent(self, kind: str) -> int:
        """Rows of ``kind`` one video latent position expands to.

        MMH3Tools reads ``per_latent = (end - start) // signature[1]`` off the
        video segment; a layout whose segment is shorter than one latent's rows
        has nothing to carry and says so.
        """
        start, end = self.first(kind)
        per_latent = (end - start) // self.signature[1]
        if per_latent < 1:
            _refuse('packed segments',
                    f'a {kind!r} segment of {end - start} rows is shorter than one of the '
                    f'{self.signature[1]} latents it packs')
        return per_latent


def block_indices(text: str) -> frozenset[int]:
    """MMH3Tools' ``_blocks``: ``'0-19, 45'`` as the DiT blocks it names.

    An empty text is every block, which is why the caller reads it as "no
    filter" rather than as the empty set.
    """
    wanted: set[int] = set()
    for piece in (text or '').replace(',', ' ').split():
        start, _, end = piece.partition('-')
        try:
            wanted.update(range(int(start), int(end or start) + 1))
        except ValueError:
            _refuse('blocks', f'{piece!r} is not a block or a block range, e.g. \'0-19\' or \'45\'')
    return frozenset(wanted)


def common_ends(first: Sequence[int], second: Sequence[int]) -> tuple[int, int]:
    """MMH3Tools' ``_common``: the token counts two id lists share at both ends.

    The prefix and the suffix are never counted over each other, so the counts
    always describe a middle that is really only in ``first``.
    """
    limit = min(len(first), len(second))
    prefix = 0
    while prefix < limit and first[prefix] == second[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and first[len(first) - 1 - suffix] == second[len(second) - 1 - suffix]:
        suffix += 1
    return prefix, suffix


def phrase_anchor(prompt_ids: Sequence[int], without_phrase_ids: Sequence[int]) -> tuple[int, int] | None:
    """MMH3Tools' ``phrase_span``, in prompt coordinates.

    ``(tokens from the phrase's start to the prompt's end, tokens after the
    phrase)`` — located from the *end* of the prompt, because the prompt is the
    tail of the text segment — or ``None`` when the phrase is not in that prompt
    (or is not a token of it). The phrase's own token count is
    ``without_phrase_ids`` removed from ``prompt_ids``; nothing here tokenises.
    """
    prefix, suffix = common_ends(prompt_ids, without_phrase_ids)
    if len(prompt_ids) - prefix - suffix <= 0:
        return None
    return len(prompt_ids) - prefix, suffix


def _applies(blocks: str, *, block_index: int | None, sigma: float | None,
             sigma_range: tuple[float, float] | None = None) -> bool:
    """MMH3Tools' own gates for one step: the block filter, then the sigma window."""
    wanted = block_indices(blocks)
    if wanted and block_index not in wanted:
        return False
    if sigma_range is not None:
        if sigma is None:
            return False
        if not sigma_range[0] <= sigma <= sigma_range[1]:
            return False
    return True


@dataclass(frozen=True)
class CarryAttention:
    """``MMH3CarryAttention``'s inputs, as the pack declares them.

    ``carry_bias`` rides the carried frames of the current chunk, and the four
    reference/guide biases ride their own segment kinds; a zero declares nothing,
    exactly as the pinned node returns the model unchanged when every bias is 0.
    """

    carry_bias: float = 0.0
    reference_bias: float = 0.0
    reference_audio_bias: float = 0.0
    guide_bias: float = 0.0
    guide_audio_bias: float = 0.0
    blocks: str = ''
    #: The window MMH3Tools computes from ``start_percent``/``end_percent``
    #: through the sampler's own ``percent_to_sigma``. The pack computes it and
    #: hands it over; nothing here invents a sigma mapping.
    sigma_range: tuple[float, float] | None = None

    def biases(self) -> tuple[tuple[str, float], ...]:
        """The ``(kind, value)`` pairs the node keeps, in its own order."""
        return tuple((kind, value) for kind, value in (
            ('ref_img', self.reference_bias), ('ref_audio', self.reference_audio_bias),
            ('cond', self.guide_bias), ('cond_audio', self.guide_audio_bias)) if value)

    def declaration(self, broker: Any, segments: PackedSegments, *, carried_latents: int = 0,
                    block_index: int | None = None, sigma: float | None = None) -> tuple[AttentionTerm, ...]:
        """This step's carried/reference/guide rows as one ``pull`` term each.

        The carried span is the first ``carried_latents`` latent positions of the
        video segment — ``[start, start + carried * per_latent)`` — and each
        declared kind contributes every one of its segments' rows. A step outside
        the block filter or the sigma window declares nothing.
        """
        if not _applies(self.blocks, block_index=block_index, sigma=sigma, sigma_range=self.sigma_range):
            return ()
        spans: list[tuple[int, int, float]] = []
        if self.carry_bias and carried_latents:
            start, end = segments.first('video')
            spans.append((start, start + carried_latents * segments.rows_per_latent('video'),
                          self.carry_bias))
        for kind, value in self.biases():
            spans += [(a, b, value) for a, b, name in segments.segments if name == kind]
        return tuple(broker.AttentionTerm(control=CONTROL_CARRY, mode=MODE,
                                          rows=tuple(range(start, end)), amount=value)
                     for start, end, value in spans if end > start)


@dataclass(frozen=True)
class PhraseAttention:
    """``MMH3PhraseAttention``'s inputs, as the pack declares them.

    ``bias`` rides the phrase's own tokens in the text segment. One bias per
    step: the per-chunk schedule belongs to the looping sampler, which is
    refused (:func:`refuse_looping_sampler`), so a run without it is chunk 0 and
    carries the node's own ``bias``.
    """

    bias: float = 0.0
    blocks: str = ''
    #: The prompt's token ids and the same prompt with the phrase removed, so the
    #: phrase's span can be found without a tokenizer. ``phrase_anchor`` reads
    #: the second as ``before + after`` from the pinned ``partition``.
    prompt_ids: tuple[int, ...] = ()
    without_phrase_ids: tuple[int, ...] = ()
    #: Phrase's value-row scale. Not a write on the ``attention`` resource, so
    #: anything but 1 is refused rather than dropped.
    value_scale: float = 1.0

    def declaration(self, broker: Any, segments: PackedSegments, *,
                    block_index: int | None = None) -> tuple[AttentionTerm, ...]:
        """The phrase's tokens as one ``pull``, or nothing when it is not there."""
        if self.value_scale != 1.0:
            _refuse(CONTROL_PHRASE,
                    f'value_scale {self.value_scale!r} scales the phrase rows\u2019 values, not their '
                    'attention scores, and the canonical attention resource carries score pulls and shares')
        if not _applies(self.blocks, block_index=block_index, sigma=None):
            return ()
        anchor = phrase_anchor(self.prompt_ids, self.without_phrase_ids)
        if anchor is None or not self.bias:
            return ()
        start, end = segments.first('text')
        if end - start != len(self.prompt_ids):
            return ()  # a text segment of another length is not this prompt
        first_row, last_row = end - anchor[0], end - anchor[1]
        if last_row <= first_row:
            return ()
        return (broker.AttentionTerm(control=CONTROL_PHRASE, mode=MODE,
                                     rows=tuple(range(first_row, last_row)), amount=self.bias),)


def refuse_looping_sampler() -> NoReturn:
    """Refuse MMH3Tools' looping sampler as an attention declaration, by name.

    The looping sampler fills a clip chunk by chunk and writes per-chunk
    ``noise_mask``/``denoise_mask`` state plus its own ``mmh3_chunk_index``
    schedule. That is not a write on the canonical ``attention`` resource — no
    ``pull`` or ``share`` reaches it — so declaring it here would be a write the
    broker cannot check. Its own bias schedule therefore comes no further than
    the node: a run without the sampler is chunk 0 and carries one ``bias``.
    """
    _refuse(LOOPING_CONTROL,
            'the looping sampler carries per-chunk masks and its own serial schedule, and the '
            'canonical attention resource carries score pulls and shares')

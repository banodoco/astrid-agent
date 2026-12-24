"""The host side of the attention broker seam — Plan 151 ``OH3-3``, CPU half.

``attention_broker`` is the algebra; this module is the host that owns it. A
pack — RAMP first — holds no layout and never passes a row count: it only names
the packed rows a write reaches and hands them to whatever object the host put
on ``transformer_options['attention_broker']``. The host publishes that broker,
runs the pack's wrapped executor while the declaration is live, then reads every
declared term back off the options slot, resolves its rows against the host's
:class:`~astrid.packs.h3_av.shared.attention_broker.PackedLayout`, and composes
them **once** with ``plan_attention``/``compose``.

That composition is the host's single admission of the declared writes: the
packs never recombine each other's terms, so the frozen order and the one-share-
per-row refusal are reached exactly where the broker already fixed them. A
missing broker, a declaration that is not a tuple of terms, and a second
``share`` on intersecting rows all refuse with the broker's own one-remedy
clause.

Evidence class: **before the wire freeze** — a CPU seam, no GPU, no model, no
``torch``: the packed layout is a plain row count and the composition runs the
broker's own algebra on tiny rows.
"""
from __future__ import annotations

from typing import Iterable, Mapping, Sequence

from .attention_broker import REMEDY, AttentionTerm, PackedLayout, compose
from .errors import PreparationError

__all__ = [
    'BROKER_KEY',
    'DECLARATION_KEYS',
    'TERMS_KEY',
    'AttentionBroker',
    'admit',
    'collect_terms',
    'publish_broker',
    'run_declared',
]

#: The slot a pack reads the host broker from and the host publishes it on.
BROKER_KEY = 'attention_broker'

#: The ``transformer_options`` keys that carry a pack declaration. RAMP is the
#: first; a later pack adds its own key here and is admitted in the same pass.
DECLARATION_KEYS = ('was_ramp',)

#: The field inside a declaration that holds the terms.
TERMS_KEY = 'declaration'


class AttentionBroker:
    """What the host publishes: the pack builds terms with the host's own class.

    RAMP's wrapper reads ``broker.AttentionTerm`` and nothing else, so exposing
    the term class is the whole contract and the broker stays this small. The
    layout belongs to the host and arrives at :func:`run_declared`, never here.
    """

    AttentionTerm = AttentionTerm


def publish_broker(transformer_options: dict, broker: object | None = None) -> object:
    """Publish the host broker on ``transformer_options`` so a pack can declare through it.

    ``broker`` is returned, so a caller can publish once and keep the object; a
    caller that passes its own must still expose ``AttentionTerm``, which
    :func:`collect_terms` checks before reading a single declaration.
    """
    published = AttentionBroker() if broker is None else broker
    transformer_options[BROKER_KEY] = published
    return published


def collect_terms(transformer_options: Mapping, keys: Sequence[str] = DECLARATION_KEYS) -> tuple:
    """Every declared term on ``transformer_options``, flattened into one tuple.

    A missing broker refuses with the broker's one remedy: with nothing on the
    slot there is nothing for a pack to declare through, so the host says so
    once rather than silently admitting nothing. Each declaration is read
    defensively — an absent key or an absent ``declaration`` field is simply no
    terms — while a declaration that is not a mapping, or that holds something
    other than a term, refuses with the same single remedy.
    """
    broker = transformer_options.get(BROKER_KEY)
    if broker is None or not hasattr(broker, 'AttentionTerm'):
        raise PreparationError(
            f'host: nothing on transformer_options[{BROKER_KEY!r}] declares an attention term; '
            f'{REMEDY}')
    terms: list[AttentionTerm] = []
    for key in keys:
        declared = transformer_options.get(key)
        if declared is None:
            continue
        if not isinstance(declared, Mapping):
            raise PreparationError(
                f'host: transformer_options[{key!r}] is not a declaration; {REMEDY}')
        group = declared.get(TERMS_KEY)
        if group is None:
            continue
        if isinstance(group, AttentionTerm):
            group = (group,)
        for term in group:
            if not isinstance(term, AttentionTerm):
                raise PreparationError(
                    f'host: transformer_options[{key!r}][{TERMS_KEY!r}] holds {term!r}, '
                    f'not an attention term; {REMEDY}')
            terms.append(term)
    return tuple(terms)


def admit(transformer_options: Mapping, layout: PackedLayout, *, logits: Sequence[float],
          mask: Sequence[float] = (), excluded: Iterable[int] = (),
          keys: Sequence[str] = DECLARATION_KEYS) -> tuple:
    """The host's single admission: collect every declaration and compose it once.

    The terms arrive with the packed rows a pack named; ``compose`` resolves
    those rows against ``layout`` and runs the broker's frozen order — pulls
    summed, one share per row, normalised once — so a second ``share`` on
    intersecting rows refuses here, through ``plan_attention``, before any row is
    read.
    """
    return compose(layout, collect_terms(transformer_options, keys),
                   logits=logits, mask=mask, excluded=excluded)


def run_declared(wrapper, transformer_options: dict, *, layout: PackedLayout,
                 logits: Sequence[float], mask: Sequence[float] = (),
                 excluded: Iterable[int] = (), keys: Sequence[str] = DECLARATION_KEYS,
                 broker: object | None = None) -> tuple:
    """Publish the broker, run a pack's wrapped executor, and admit what it declared.

    ``wrapper(executor, transformer_options)`` is the pack side (RAMP's
    ``AnchorAttention.wrapper``): it reads the broker off the slot, declares its
    terms, calls ``executor`` while they are live, and takes them back on exit.
    The executor handed to it is this host's one admission, so the row the
    wrapper returns is the composed result of every declaration it made.
    """
    publish_broker(transformer_options, broker)

    def executor(options: Mapping) -> tuple:
        return admit(options, layout, logits=logits, mask=mask, excluded=excluded, keys=keys)

    return wrapper(executor, transformer_options)

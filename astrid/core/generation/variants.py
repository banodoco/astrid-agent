"""``generate --vary``: one generation request, one job per value of exactly one input.

The variants are the caller's own request with a single field replaced (the selected entry's
``vary_inputs`` hook, or the named declared input). Each variant then goes through the one
generate path: every variant is dry-run first, and nothing is submitted unless all are ready.
The varied value lives in the variant's own request, which its task records as its input.
"""

from __future__ import annotations

import json
import random
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field as dataclass_field
from pathlib import Path
from typing import Any

MAX_VARIANTS = 32
#: Random seeds stay within 32 bits so every engine's seed input accepts them.
_SEED_LIMIT = 2 ** 32
_USAGE = "--vary needs NAME=VALUES: seed=random:4, seed=1,7,42, prompt=@prompts.txt or steps=8,12"
_READY = ('ready', 'ready_with_warnings')


@dataclass(frozen=True)
class VarySpec:
    """The one varied field and its values, in order."""

    field: str
    values: tuple[Any, ...]
    random: bool = False

    def label(self, index: int) -> str:
        if self.field == 'prompt':
            return f'prompt#{index + 1}'
        return f'{self.field}={self.values[index]}'


@dataclass
class Variant:
    label: str
    value: Any
    inputs: dict[str, Any]
    state: str = 'pending'
    task_id: str | None = None
    media: list[str] = dataclass_field(default_factory=list)
    paths: list[str] = dataclass_field(default_factory=list)
    reason: str | None = None

    def row(self) -> dict[str, Any]:
        row = {'label': self.label, 'value': self.value, 'state': self.state,
               'task_id': self.task_id, 'media': list(self.media)}
        if self.paths:
            row['paths'] = list(self.paths)
        if self.reason:
            row['reason'] = self.reason
        return row


def _coerce(field: str, item: Any) -> Any:
    if field == 'prompt':
        if not isinstance(item, str) or not item.strip():
            raise ValueError('each varied prompt must be non-empty text')
        return item
    if isinstance(item, str):
        try:
            item = json.loads(item)
        except ValueError:
            pass
    if field == 'seed':
        if type(item) is not int or item < 0:
            raise ValueError(f'each varied seed must be a non-negative integer, not {item!r}')
        return item
    if item is None or isinstance(item, (dict, list)):
        raise ValueError(f'each varied {field} must be a single value, not {item!r}')
    if isinstance(item, str) and not item.strip():
        raise ValueError(f'each varied {field} must be non-empty')
    return item


def _random_seeds(count: int, rng: Any) -> list[int]:
    seeds: list[int] = []
    while len(seeds) < count:
        seed = rng.randrange(_SEED_LIMIT)
        if seed not in seeds:
            seeds.append(seed)
    return seeds


def _file_items(path_text: str) -> list[Any]:
    path = Path(path_text).expanduser()
    try:
        text = path.read_text(encoding='utf-8-sig')
    except OSError as exc:
        raise ValueError(f'cannot read --vary values from {path}: {exc}') from exc
    if text.lstrip().startswith('['):
        return _json_items(text, str(path))
    return [line.strip() for line in text.splitlines() if line.strip()]


def _json_items(text: str, where: str) -> list[Any]:
    try:
        items = json.loads(text)
    except ValueError as exc:
        raise ValueError(f'--vary values in {where} are not a JSON array: {exc}') from exc
    if not isinstance(items, list):
        raise ValueError(f'--vary values in {where} must be a JSON array')
    return items


def parse_vary(text: str, *, rng: Any = None) -> VarySpec:
    """Parse ``NAME=random:N``, ``NAME=a,b,c``, ``NAME=[json array]`` or ``NAME=@file``.

    A file holds one value per line, or a JSON array. Values must all differ.
    """
    name, separator, spec = str(text).partition('=')
    name = name.strip()
    if not separator or not name or not spec.strip():
        raise ValueError(_USAGE)
    randomized = spec.startswith('random:')
    if randomized:
        if name != 'seed':
            raise ValueError('random:N values are only for seed; list the values instead')
        count_text = spec[len('random:'):]
        if not count_text.isdigit() or not 1 <= int(count_text) <= MAX_VARIANTS:
            raise ValueError(f'seed=random:N needs N from 1 to {MAX_VARIANTS}')
        items: list[Any] = _random_seeds(int(count_text), rng or random.SystemRandom())
    elif spec.startswith('@'):
        items = _file_items(spec[1:])
    elif spec.lstrip().startswith('['):
        items = _json_items(spec, '--vary')
    else:
        items = [part.strip() for part in spec.split(',')]
        if any(not part for part in items):
            raise ValueError(f'--vary {name} has an empty value; for prompts use @FILE or a JSON array')
    values = tuple(_coerce(name, item) for item in items)
    if not values:
        raise ValueError(f'--vary {name} has no values')
    if len(values) > MAX_VARIANTS:
        raise ValueError(f'--vary makes at most {MAX_VARIANTS} variants; got {len(values)}')
    seen: set[str] = set()
    for index, value in enumerate(values):
        key = json.dumps(value, sort_keys=True)
        if key in seen:
            raise ValueError(f'--vary {name} repeats a value ({VarySpec(name, values).label(index)}); variants must differ')
        seen.add(key)
    return VarySpec(name, values, randomized)


def build_variants(spec: VarySpec, base: Mapping[str, Any], vary: Callable[..., Mapping[str, Any]],
                   scratch: Path) -> list[Variant]:
    """One input set per value; ``vary(inputs, field=, value=, scratch=)`` replaces only the field."""
    variants = []
    for index, value in enumerate(spec.values):
        directory = Path(scratch) / f'variant-{index + 1}'
        directory.mkdir(parents=True, exist_ok=True)
        inputs = dict(vary(dict(base), field=spec.field, value=value, scratch=directory))
        variants.append(Variant(spec.label(index), value, inputs))
    return variants


def folder_name(label: str) -> str:
    """A variant's output folder under ``--out``: its label with path-unsafe characters replaced."""
    return re.sub(r'[^A-Za-z0-9._-]+', '-', label).strip('-.') or 'variant'


def _message(exc: BaseException) -> str:
    message = getattr(exc, 'cause', None) or getattr(exc, 'message', None) or str(exc)
    return str(message).strip().splitlines()[0] if str(message).strip() else type(exc).__name__


def _blocked_reason(payload: Mapping[str, Any]) -> str | None:
    issues = [issue for issue in payload.get('issues') or [] if isinstance(issue, Mapping)
              and issue.get('severity') == 'error']
    return '; '.join(str(issue.get('message') or issue.get('code')) for issue in issues) or None


def _media(payload: Mapping[str, Any]) -> list[str]:
    from astrid.sdk.media_ids import media_id_text

    manifest = payload.get('manifest') if isinstance(payload.get('manifest'), Mapping) else {}
    media = []
    for row in manifest.get('outputs') or []:
        if isinstance(row, Mapping) and row.get('role', 'result') == 'result':
            reference = row.get('digest') or row.get('sha256') or row.get('content_hash') or row.get('object_id')
            if reference:
                media.append(media_id_text(reference))
    return media


def dry_run_all(variants: Sequence[Variant], run: Callable[[Variant], Mapping[str, Any]]) -> bool:
    """Dry-run every variant; True only when every one is ready."""
    for variant in variants:
        try:
            payload = run(variant)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - each refusal is reported against its variant
            variant.state, variant.reason = 'invalid', _message(exc)
            continue
        status = payload.get('status', 'ready') if isinstance(payload, Mapping) else 'ready'
        variant.state = status if isinstance(status, str) else 'ready'
        if variant.state not in _READY:
            variant.reason = _blocked_reason(payload) if isinstance(payload, Mapping) else None
    return all(variant.state in _READY for variant in variants)


def submit_all(variants: Sequence[Variant], run: Callable[[Variant], Mapping[str, Any]], *, wait: bool) -> bool:
    """Admit each variant as its own task; True when none failed."""
    for variant in variants:
        try:
            payload = run(variant)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - one failed variant does not stop the others
            variant.state, variant.reason = 'failed', _message(exc)
            variant.task_id = getattr(exc, 'task_id', None)
            continue
        payload = payload if isinstance(payload, Mapping) else {}
        variant.task_id = payload.get('kernel_task_id') or payload.get('task_id')
        if wait:
            variant.state = 'succeeded'
            variant.media = _media(payload)
            variant.paths = [str(path) for path in payload.get('image_paths') or []]
        else:
            variant.state = 'replayed' if payload.get('replayed') else 'admitted'
    return all(variant.state != 'failed' for variant in variants)


def render(spec: VarySpec, variants: Sequence[Variant], *, as_json: bool, output: Any) -> None:
    if as_json:
        print(json.dumps({'field': spec.field, 'random': spec.random,
                          'variants': [variant.row() for variant in variants]},
                         indent=2, sort_keys=True), file=output)
        return
    rows = [('variant', 'task', 'state', 'media')]
    rows += [(variant.label, variant.task_id or '-', variant.state, ', '.join(variant.media) or '-')
             for variant in variants]
    widths = [max(len(row[column]) for row in rows) for column in range(3)]
    for row in rows:
        print('  '.join(cell.ljust(width) for cell, width in zip(row, widths)) + '  ' + row[3], file=output)
    for variant in variants:
        if variant.reason:
            print(f'{variant.label}: {variant.reason}', file=output)
    if spec.field == 'prompt':
        for variant in variants:
            text = ' '.join(str(variant.value).split())
            print(f'{variant.label}: {text if len(text) <= 80 else text[:79] + "…"}', file=output)

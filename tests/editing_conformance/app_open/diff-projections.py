"""Compare only the canonical projections of the three journey snapshots."""
import json
import sys
from pathlib import Path

NAMES = ('before-update', 'after-rollback', 'after-re-update')


def differences(left, right, path='$'):
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(left.keys() | right.keys()):
            p = f'{path}.{key}'
            if key not in left:
                yield {'path': p, 'before': {'missing': True}, 'after': right[key]}
            elif key not in right:
                yield {'path': p, 'before': left[key], 'after': {'missing': True}}
            else:
                yield from differences(left[key], right[key], p)
    elif isinstance(left, list) and isinstance(right, list):
        for i in range(max(len(left), len(right))):
            p = f'{path}[{i}]'
            if i >= len(left):
                yield {'path': p, 'before': {'missing': True}, 'after': right[i]}
            elif i >= len(right):
                yield {'path': p, 'before': left[i], 'after': {'missing': True}}
            else:
                yield from differences(left[i], right[i], p)
    elif type(left) is not type(right) or left != right:
        yield {'path': path, 'before': left, 'after': right}


def main():
    if len(sys.argv) != 4:
        raise SystemExit('usage: diff-projections.py BEFORE AFTER_ROLLBACK AFTER_RE_UPDATE')
    docs = [json.loads(Path(path).read_text()) for path in sys.argv[1:]]
    for name, doc in zip(NAMES, docs, strict=True):
        if type(doc.get('format_version')) is not int or doc['format_version'] != 1 or doc.get('snapshot') != name or 'projection' not in doc:
            raise ValueError(f'invalid {name} projection')
    result = {name: list(differences(docs[0]['projection'], doc['projection']))
              for name, doc in zip(NAMES[1:], docs[1:], strict=True)}
    print(json.dumps({'format_version': 1, 'differences_from_before_update': result}, sort_keys=True))
    return int(any(result.values()))


if __name__ == '__main__':
    sys.exit(main())

"""Check that the static evidence inventory's summaries follow its claim lists."""
import collections
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PATH = ROOT / 'docs/qualification/row-4-evidence/coverage.json'


def main():
    data = json.loads(PATH.read_text())
    for section in ('operations', 'routes', 'sdk_writers'):
        entries = data[section]
        assert len({entry['name'] for entry in entries}) == len(entries), section
        for entry in entries:
            established = entry['established']
            not_established = entry['not_established']
            assert established and not_established and all(
                isinstance(item, str) and item.strip() for item in established + not_established
            ), entry['name']
            expected = 'Established: ' + ' '.join(established) + ' Not established: ' + ' '.join(not_established)
            assert entry['reason'] == expected, entry['name']
            assert entry['status'] != 'covered', entry['name']
        actual = collections.Counter(entry['status'] for entry in entries)
        counts = data['counts'][section]
        assert counts['found'] == len(entries), section
        assert all(count == actual[status] for status, count in counts.items() if status != 'found'), section
        assert set(actual) <= set(counts), section
    print('Claim summaries and counts match the authoritative lists.')


if __name__ == '__main__':
    main()

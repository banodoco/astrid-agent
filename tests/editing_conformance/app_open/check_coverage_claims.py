"""Check evidence summaries, counts and references to fixture tests."""
import ast
import collections
import functools
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PATH = ROOT / 'docs/qualification/row-4-evidence/coverage.json'


@functools.cache
def test_functions(source):
    path = ROOT / source
    assert path.is_file() and path.is_relative_to(ROOT / 'tests'), source
    return {
        node.name: node for node in ast.parse(path.read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name.startswith('test_')
    }


def check_test_id(test_id):
    source, separator, node_id = test_id.partition('::')
    assert separator, test_id
    name, parametrized, parameter = node_id.partition('[')
    function = test_functions(source).get(name)
    assert function is not None, test_id
    if parametrized:
        # The inventory uses simple string IDs from single-argument lists.
        assert parameter.endswith(']'), test_id
        assert any(
            isinstance(decorator, ast.Call)
            and ast.unparse(decorator.func) == 'pytest.mark.parametrize'
            and len(decorator.args) >= 2
            and isinstance(decorator.args[1], (ast.List, ast.Tuple))
            and any(isinstance(item, ast.Constant) and item.value == parameter[:-1]
                    for item in decorator.args[1].elts)
            for decorator in function.decorator_list
        ), test_id


def main():
    data = json.loads(PATH.read_text())
    for section in ('operations', 'routes', 'sdk_writers'):
        entries = data[section]
        assert len({entry['name'] for entry in entries}) == len(entries), section
        for entry in entries:
            established = entry['established']
            not_established = entry['not_established']
            observations = entry.get('observations', [])
            assert established and not_established and all(
                isinstance(item, str) and item.strip()
                for item in established + not_established + observations
            ), entry['name']
            expected = 'Established: ' + ' '.join(established) + ' Not established: ' + ' '.join(not_established)
            if observations:
                expected += ' Observed in the fixture: ' + ' '.join(observations)
            assert entry['reason'] == expected, entry['name']
            assert entry['status'] != 'covered', entry['name']
            test_id = entry.get('test_id')
            supporting = entry.get('supporting_test_ids', [])
            witnesses = ([test_id] if test_id else []) + supporting
            assert len(set(witnesses)) == len(witnesses), entry['name']
            for witness in witnesses:
                check_test_id(witness)
        actual = collections.Counter(entry['status'] for entry in entries)
        counts = data['counts'][section]
        assert counts['found'] == len(entries), section
        assert all(count == actual[status] for status, count in counts.items() if status != 'found'), section
        assert set(actual) <= set(counts), section
    print('Claim summaries, counts and fixture references are consistent.')


if __name__ == '__main__':
    main()

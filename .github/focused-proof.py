#!/usr/bin/env python3
"""Validate focused-proof selectors and run each separately with a JUnit report."""
import os
import re
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

KIND = 'python'
H3_ENGINE_TEST = 'tests/packs/h3_av/test_pack_testkit.py'
H3_ENGINE_LANE = ['bash', 'scripts/worker-env/h3-engine-deps.sh']

if KIND == "python":
    SIMPLE = r"tests/(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.py(?:::[A-Za-z0-9_][A-Za-z0-9_]*(?:\[[A-Za-z0-9_.-]+\])?)*"
    # A whole line may be one pytest node id whose final parameter id holds any characters.
    NODE_ID = r"tests/(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.py(?:::[A-Za-z0-9_][A-Za-z0-9_]*)*::[A-Za-z0-9_][A-Za-z0-9_]*\[.+\]"
else:
    SIMPLE = r"(?:src|config/vite|supabase/functions)/(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.test\.tsx?"
    NODE_ID = None

def _valid(selector, pattern):
    path = selector.split('::', 1)[0]
    return (pattern is not None and not selector.startswith('-') and re.fullmatch(pattern, selector) is not None
            and not any(part in ('.', '..') for part in path.split('/')))

def node_ids(value):
    """Selectors one per line; a line of simple selectors may hold several, space-separated."""
    chosen = []
    for line in value.splitlines():
        line = line.strip()
        if not line:
            continue
        words = line.split()
        if all(_valid(word, SIMPLE) for word in words):
            chosen.extend(words)
        elif _valid(line, NODE_ID):
            chosen.append(line)
        else:
            raise ValueError(f"invalid selector: {line!r}")
    return chosen

def selectors(value):
    chosen = node_ids(value)
    if not chosen:
        raise ValueError("empty Proof selector list")
    return chosen

def deselections(value):
    chosen = node_ids(value)
    if chosen and KIND != 'python':
        raise ValueError("deselect is only supported for pytest")
    return chosen

def split_selection(value, group_value=None):
    """(splits, group) from PROOF_SPLITS/PROOF_GROUP; unset means a single group."""
    def parse(raw, label):
        text = (raw or '').strip()
        if not text:
            return 1
        if not re.fullmatch(r'[0-9]+', text) or int(text) < 1:
            raise ValueError(f'{label} must be a positive integer: {raw!r}')
        return int(text)
    splits = parse(value, 'splits')
    group = parse(group_value, 'group')
    if group > splits:
        raise ValueError(f'group must be between 1 and splits ({splits}): {group_value!r}')
    return splits, group

def _pytest_prefix(selector):
    return [*H3_ENGINE_LANE, 'run'] if uses_h3_engine(selector) else [sys.executable, '-m', 'pytest']

def _selection_args(selector, deselect, splits, group, exact_node_marker_override):
    # An explicit node id overrides a marker filter in pytest config/-addopts;
    # a file selector keeps that filter, so it still runs only its lane's tests.
    override = ['-m', ''] if exact_node_marker_override and '::' in selector else []
    split_args = ['--splits', str(splits), '--group', str(group),
                  '--durations-path', 'tests/.test_durations'] if splits > 1 else []
    return override, [selector, *(arg for node in deselect for arg in ('--deselect', node)), *split_args]

def pytest_command(selector, report, deselect=(), splits=1, group=1, exact_node_marker_override=True):
    splits, group = split_selection(str(splits), str(group))
    override, rest = _selection_args(selector, deselect, splits, group, exact_node_marker_override)
    return [*_pytest_prefix(selector), '-q', '-rA', *override, *rest, f'--junitxml={report}']

def _group_has_no_cases(selector, deselect, splits, group, exact_node_marker_override):
    """True when pytest-split assigns this selector nothing in this group."""
    override, rest = _selection_args(selector, deselect, splits, group, exact_node_marker_override)
    command = [*_pytest_prefix(selector), '--collect-only', '-q', *override, *rest]
    result = subprocess.run(command, capture_output=True, text=True)
    collected = sum('::' in line for line in result.stdout.splitlines())
    return result.returncode == 5 and collected == 0

def trailer(message):
    # git's trailer parser excludes lookalikes in the body and handles the final block.
    p = subprocess.run(['git', 'interpret-trailers', '--parse'], input=message, text=True, capture_output=True, check=True)
    values = [line[6:].strip() for line in p.stdout.splitlines() if line.lower().startswith('proof:')]
    if len(values) != 1:
        raise ValueError('expected exactly one Proof: trailer')
    return values[0]

def uses_h3_engine(selector):
    return selector.split('::', 1)[0] == H3_ENGINE_TEST

def run(exact_node_marker_override=True):
    explicit = os.environ.get('PROOF_SELECTORS', '')
    message = subprocess.check_output(['git', 'show', '-s', '--format=%B', 'HEAD'], text=True)
    chosen = selectors(explicit if explicit.strip() else trailer(message))
    deselect = deselections(os.environ.get('PROOF_DESELECT', ''))
    splits, group = split_selection(os.environ.get('PROOF_SPLITS'), os.environ.get('PROOF_GROUP'))
    reports = Path(os.environ['REPORT_DIR'])
    reports.mkdir(parents=True, exist_ok=True)
    if any(uses_h3_engine(selector) for selector in chosen):
        subprocess.run([*H3_ENGINE_LANE, 'setup'], check=True)
    failed = False
    for index, selector in enumerate(chosen):
        report = reports / f'proof-{index + 1}.xml'
        if KIND == 'python':
            command = pytest_command(selector, report, deselect, splits=splits, group=group,
                                     exact_node_marker_override=exact_node_marker_override)
            env = os.environ.copy()
        else:
            env = dict(os.environ, FOCUSED_PROOF_FILE=selector)
            command = ['./node_modules/.bin/vitest', 'run', '--config', '.github/focused-proof.config.ts', '--reporter=default', '--reporter=junit', f'--outputFile.junit={report}']
        print(f'Running {selector}', flush=True)
        result = subprocess.run(command, env=env)
        segment_failed = result.returncode != 0
        try:
            cases = ET.parse(report).getroot().findall('.//testcase')
            executed = sum(case.find('skipped') is None for case in cases)
            if not executed:
                # Splits: a group assigned none of this selector's cases is
                # empty by design (exit 5); another group runs them. Any
                # other empty result still fails here, in every group.
                assigned = (splits > 1 and KIND == 'python'
                            and result.returncode in (0, 5)
                            and _group_has_no_cases(selector, deselect, splits, group,
                                                    exact_node_marker_override))
                if not assigned:
                    print(f'{selector}: no test ran', file=sys.stderr)
                    failed = True
                else:
                    segment_failed = False
        except (OSError, ET.ParseError) as exc:
            print(f'{selector}: missing or invalid report: {exc}', file=sys.stderr)
            failed = True
        failed |= segment_failed
    return int(failed)

class SelectorTests(unittest.TestCase):
    def test_valid(self):
        example = 'tests/test_example.py::TestThing::test_case[param-1]' if KIND == 'python' else 'src/example.test.tsx'
        self.assertEqual(selectors(example), [example])
    def test_reject(self):
        for value in ('', '--help', '../tests/test_a.py', 'tests/../test_x.py', 'src/a.test.ts;touch', 'src/a.test.ts\n--help',
                      '-k x', '--deselect tests/test_a.py::t[x y]', '-tests/test_a.py::t[x y]', 'tests/test_a.py\n-p no:cacheprovider',
                      'scripts/test_a.py::t[x y]', 'tests/../scripts/test_a.py::t[x y]', '/etc/test_a.py::t[x y]',
                      'tests/test_a.py::t[x y] ; touch'):
            with self.subTest(value=value), self.assertRaises(ValueError): selectors(value)
    def test_node_id_with_spaces_and_punctuation(self):
        node = "tests/packs/h3_av/test_generation.py::test_unsupported_generation_requests_fail_at_admission[updates6-PreparationError-builder slots {'image': 9, 'video': 3, 'audio': 3}: image has 10 references (limit 9)]"
        self.assertEqual(selectors(node), [node])
        self.assertEqual(selectors(f'  {node}\r\n'), [node])
    def test_one_selector_per_line(self):
        nodes = ['tests/a/test_g.py::test_x[updates0-H3RequestError-request contains unsupported field(s): source]',
                 'tests/a/test_g.py::test_y[settings1-phase1-zero evaluated steps]', 'tests/a/test_h.py::test_z[raw0]']
        self.assertEqual(selectors('\n'.join(nodes) + '\n\n'), nodes)
    def test_space_separated_line_still_splits(self):
        line = 'tests/test_a.py tests/b/test_c.py::test_d[raw0] tests/b/test_c.py::TestE::test_f'
        self.assertEqual(selectors(line), line.split())
        self.assertEqual(selectors(f'{line}\ntests/test_g.py::t[a b]'), [*line.split(), 'tests/test_g.py::t[a b]'])
    def test_deselect_passed_as_list_arguments(self):
        self.assertEqual(deselections(''), [])
        drop = ['tests/a/test_g.py::test_generation_assets_use_recipe_lock_revisions', 'tests/a/test_g.py::test_x[a b; $(touch c)]']
        self.assertEqual(deselections('\n'.join(drop)), drop)
        command = pytest_command('tests/a/test_g.py', 'r.xml', drop)
        self.assertEqual(command[-5:], ['--deselect', drop[0], '--deselect', drop[1], '--junitxml=r.xml'])
        self.assertEqual(command[:3], [sys.executable, '-m', 'pytest'])
        for value in ('-k x', 'tests/test_a.py\n--deselect=x', 'scripts/test_a.py::t[x]'):
            with self.subTest(value=value), self.assertRaises(ValueError): deselections(value)
    def test_split_selection(self):
        self.assertEqual(split_selection(None), (1, 1))
        self.assertEqual(split_selection(''), (1, 1))
        self.assertEqual(split_selection('1'), (1, 1))
        self.assertEqual(split_selection(' 3 ', '2'), (3, 2))
        self.assertEqual(split_selection('8', '8'), (8, 8))
        for value, group in (('0', None), ('-1', None), ('x', None), ('2.0', None), ('+2', None),
                             ('2', '0'), ('2', '3'), ('', '2'), ('2', 'x')):
            with self.subTest(value=value, group=group), self.assertRaises(ValueError):
                split_selection(value, group)
    def test_pytest_command_splits(self):
        self.assertEqual(pytest_command('tests/a/test_g.py', 'r.xml'),
                         [sys.executable, '-m', 'pytest', '-q', '-rA', 'tests/a/test_g.py', '--junitxml=r.xml'])
        self.assertEqual(pytest_command('tests/a/test_g.py', 'r.xml', splits=3, group=2),
                         [sys.executable, '-m', 'pytest', '-q', '-rA', 'tests/a/test_g.py',
                          '--splits', '3', '--group', '2', '--durations-path', 'tests/.test_durations',
                          '--junitxml=r.xml'])
        for value in ('0', 'x'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                pytest_command('tests/a/test_g.py', 'r.xml', splits=value)
    def test_trailer(self):
        self.assertEqual(trailer('Subject\n\nProof: one two\n'), 'one two')
        for message in ('Subject\n\nbody Proof: nope\n', 'Subject\n\nProof: a\nProof: b\n'):
            with self.assertRaises(ValueError): trailer(message)
    def test_h3_engine_file_and_node(self):
        self.assertTrue(uses_h3_engine(H3_ENGINE_TEST))
        self.assertTrue(uses_h3_engine(f'{H3_ENGINE_TEST}::test_real_tiny_h3_one_euler_step_and_receipt'))
        self.assertFalse(uses_h3_engine('tests/packs/h3_av/test_socket_receipt_labels.py'))

if __name__ == '__main__':
    if sys.argv[1:] == ['--self-test']:
        unittest.main(argv=[sys.argv[0]])
    else:
        try: sys.exit(run())
        except (ValueError, subprocess.CalledProcessError) as exc:
            print(f'focused proof: {exc}', file=sys.stderr)
            sys.exit(1)

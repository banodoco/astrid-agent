#!/usr/bin/env python3
"""Validate focused-proof selectors and run each separately with a JUnit report."""
import json
import os
import re
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

KIND = 'python'
ENGINE_DEPS_LANE = ['bash', 'scripts/worker-env/h3-engine-deps.sh']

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

def pytest_command(selector, report, deselect=(), *, declared, exact_node_marker_override=True):
    engine = uses_engine_deps(selector, declared)
    pytest = [*ENGINE_DEPS_LANE, 'run'] if engine else [sys.executable, '-m', 'pytest']
    command = [*pytest, '-q', '-rA']
    # An explicit ordinary node opts in only for this run. Keep the engine lane's marker.
    if not engine and exact_node_marker_override and '::' in selector:
        command.extend(['-m', ''])
    return [*command, selector, *(arg for node in deselect for arg in ('--deselect', node)), f'--junitxml={report}']

def trailer(message):
    # git's trailer parser excludes lookalikes in the body and handles the final block.
    p = subprocess.run(['git', 'interpret-trailers', '--parse'], input=message, text=True, capture_output=True, check=True)
    values = [line[6:].strip() for line in p.stdout.splitlines() if line.lower().startswith('proof:')]
    if len(values) != 1:
        raise ValueError('expected exactly one Proof: trailer')
    return values[0]

def engine_deps_files(root):
    """Read pack-local test declarations; only files within that pack may route."""
    declared = set()
    for path in sorted(root.glob('tests/packs/*/focused-proof.json')):
        value = json.loads(path.read_text(encoding='utf-8'))
        if (not isinstance(value, dict) or set(value) != {'engine_deps'}
                or not isinstance(value['engine_deps'], list)):
            raise ValueError(f'{path}: expected an engine_deps file list')
        prefix = path.parent.relative_to(root).as_posix()
        for filename in value['engine_deps']:
            if not isinstance(filename, str) or '::' in filename:
                raise ValueError(f'{path}: engine_deps entries must be relative test files')
            selector = f'{prefix}/{filename}'
            if selectors(selector) != [selector] or not (root / selector).is_file():
                raise ValueError(f'{path}: invalid engine_deps file {filename!r}')
            declared.add(selector)
    return declared

def uses_engine_deps(selector, declared):
    return selector.split('::', 1)[0] in declared

def run(*, exact_node_marker_override=True):
    explicit = os.environ.get('PROOF_SELECTORS', '')
    message = subprocess.check_output(['git', 'show', '-s', '--format=%B', 'HEAD'], text=True)
    chosen = selectors(explicit if explicit.strip() else trailer(message))
    deselect = deselections(os.environ.get('PROOF_DESELECT', ''))
    reports = Path(os.environ['REPORT_DIR'])
    reports.mkdir(parents=True, exist_ok=True)
    declared = engine_deps_files(Path(__file__).resolve().parents[1]) if KIND == 'python' else set()
    if any(uses_engine_deps(selector, declared) for selector in chosen):
        subprocess.run([*ENGINE_DEPS_LANE, 'setup'], check=True)
    failed = False
    for index, selector in enumerate(chosen):
        report = reports / f'proof-{index + 1}.xml'
        if KIND == 'python':
            command = pytest_command(selector, report, deselect, declared=declared,
                                     exact_node_marker_override=exact_node_marker_override)
            env = os.environ.copy()
            # The argv pairs apply to this invocation, not to nested proof runs.
            env.pop('PROOF_DESELECT', None)
        else:
            env = dict(os.environ, FOCUSED_PROOF_FILE=selector)
            command = ['./node_modules/.bin/vitest', 'run', '--config', '.github/focused-proof.config.ts', '--reporter=default', '--reporter=junit', f'--outputFile.junit={report}']
        print(f'Running {selector}', flush=True)
        result = subprocess.run(command, env=env)
        try:
            cases = ET.parse(report).getroot().findall('.//testcase')
            executed = sum(case.find('skipped') is None for case in cases)
            if not executed:
                print(f'{selector}: no test ran', file=sys.stderr)
                failed = True
        except (OSError, ET.ParseError) as exc:
            print(f'{selector}: missing or invalid report: {exc}', file=sys.stderr)
            failed = True
        failed |= result.returncode != 0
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
        command = pytest_command('tests/a/test_g.py', 'r.xml', drop, declared=set())
        self.assertEqual(command[-5:], ['--deselect', drop[0], '--deselect', drop[1], '--junitxml=r.xml'])
        self.assertEqual(command[:3], [sys.executable, '-m', 'pytest'])
        for value in ('-k x', 'tests/test_a.py\n--deselect=x', 'scripts/test_a.py::t[x]'):
            with self.subTest(value=value), self.assertRaises(ValueError): deselections(value)
    def test_trailer(self):
        self.assertEqual(trailer('Subject\n\nProof: one two\n'), 'one two')
        for message in ('Subject\n\nbody Proof: nope\n', 'Subject\n\nProof: a\nProof: b\n'):
            with self.assertRaises(ValueError): trailer(message)
    def test_pack_engine_file_and_node(self):
        declared = engine_deps_files(Path(__file__).resolve().parents[1])
        h3 = 'tests/packs/h3_av/test_pack_testkit.py'
        self.assertTrue(uses_engine_deps(h3, declared))
        self.assertTrue(uses_engine_deps(f'{h3}::test_real_tiny_h3_one_euler_step_and_receipt', declared))
        self.assertFalse(uses_engine_deps('tests/packs/h3_av/test_socket_receipt_labels.py', declared))
        self.assertTrue(uses_engine_deps('tests/packs/toy_library/test_engine_deps.py', declared))
    def test_exact_node_clears_marker_deselection(self):
        node = 'tests/a/test_g.py::test_x[selected]'
        self.assertEqual(pytest_command(node, 'r.xml', declared=set()), [sys.executable, '-m', 'pytest', '-q', '-rA', '-m', '', node, '--junitxml=r.xml'])
        self.assertEqual(pytest_command('tests/a/test_g.py', 'r.xml', declared=set()), [sys.executable, '-m', 'pytest', '-q', '-rA', 'tests/a/test_g.py', '--junitxml=r.xml'])
        self.assertNotIn('', pytest_command(node, 'r.xml', declared=set(), exact_node_marker_override=False))
    def test_declared_file_and_node_commands_keep_deselections(self):
        declared = engine_deps_files(Path(__file__).resolve().parents[1])
        for path in sorted(declared):
            node = f'{path}::test_case[one two/three]'
            for selector in (path, node):
                with self.subTest(selector=selector):
                    self.assertEqual(pytest_command(selector, 'r.xml', [node], declared=declared),
                                     [*ENGINE_DEPS_LANE, 'run', '-q', '-rA', selector,
                                      '--deselect', node, '--junitxml=r.xml'])

if __name__ == '__main__':
    if sys.argv[1:] == ['--self-test']:
        unittest.main(argv=[sys.argv[0]])
    else:
        try: sys.exit(run())
        except (ValueError, subprocess.CalledProcessError) as exc:
            print(f'focused proof: {exc}', file=sys.stderr)
            sys.exit(1)

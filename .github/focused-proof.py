#!/usr/bin/env python3
"""Validate focused-proof selectors and run each separately with a JUnit report."""
import os
import re
import shlex
import subprocess
import sys
import tomllib
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

KIND = 'python'
H3_ENGINE_TEST = 'tests/packs/h3_av/test_pack_testkit.py'
H3_ENGINE_LANE = ['bash', 'scripts/worker-env/h3-engine-deps.sh']
# Whole files whose integration tests are offline CPU proof; exact paths only.
OFFLINE_CPU_INTEGRATION_FILES = frozenset({
    'tests/integrations/test_machine_provider_contract_cpu.py',
    'tests/integrations/test_remote_machine_cpu.py',
    'tests/integrations/test_workflow_file_placements_cpu.py',
})
# Files that run in their own hosted job: a very long file whose pytest process the runner has lost
# mid-file (astrid-dev#4565), so a loss shows up on its own job and not on the other selectors.
OWN_JOB_FILES = ('tests/integrations/test_remote_machine_cpu.py',)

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

def _default_marker_expression():
    """The -m filter from pyproject addopts (the single source); fail closed if unrecognized."""
    config = Path.cwd() / 'pyproject.toml'
    if not config.is_file():
        raise ValueError(f'missing default pytest configuration: {config}')
    try:
        data = tomllib.loads(config.read_text(encoding='utf-8'))
        addopts = data['tool']['pytest']['ini_options']['addopts']
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError, KeyError, TypeError) as exc:
        raise ValueError(f'unrecognized default pytest configuration: {config}') from exc
    if isinstance(addopts, str):
        words = shlex.split(addopts)
    elif isinstance(addopts, list) and all(isinstance(word, str) for word in addopts):
        words = [word for item in addopts for word in shlex.split(item)]
    else:
        raise ValueError(f'unrecognized default marker filter: {addopts!r}')
    if words.count('-m') != 1 or words.index('-m') + 1 >= len(words):
        raise ValueError(f'unrecognized default marker filter: {addopts!r}')
    expression = words[words.index('-m') + 1]
    terms = re.split(r'\s+and\s+', expression.strip())
    names = []
    for term in terms:
        match = re.fullmatch(r'not\s+([A-Za-z_][A-Za-z0-9_]*)', term.strip())
        if match is None:
            raise ValueError(f'unrecognized default marker filter: {expression!r}')
        names.append(match.group(1))
    if names.count('integration') != 1 or len(set(names)) != len(names):
        raise ValueError(f'unrecognized default marker filter: {expression!r}')
    return ' and '.join('integration' if name == 'integration' else f'not {name}' for name in names)

def marker_override(selector):
    """Marker override for an exact listed whole file; None keeps the original argv."""
    if KIND != 'python' or selector not in OFFLINE_CPU_INTEGRATION_FILES:
        return None
    return _default_marker_expression()

def pytest_command(selector, report, deselect=()):
    pytest = [*H3_ENGINE_LANE, 'run'] if uses_h3_engine(selector) else [sys.executable, '-m', 'pytest']
    override = marker_override(selector)
    marker = ['-m', override] if override else []
    return [*pytest, '-q', '-rA', *marker, selector, *(arg for node in deselect for arg in ('--deselect', node)), f'--junitxml={report}']

def for_part(chosen, part):
    """The selectors a job runs: PART 'main' skips the own-job files, 'remote' runs only them, '' runs all."""
    if part not in ('main', 'remote'):
        return chosen
    own = [selector for selector in chosen if selector.split('::', 1)[0] in OWN_JOB_FILES]
    return own if part == 'remote' else [selector for selector in chosen if selector not in own]

def trailer(message):
    # git's trailer parser excludes lookalikes in the body and handles the final block.
    p = subprocess.run(['git', 'interpret-trailers', '--parse'], input=message, text=True, capture_output=True, check=True)
    values = [line[6:].strip() for line in p.stdout.splitlines() if line.lower().startswith('proof:')]
    if len(values) != 1:
        raise ValueError('expected exactly one Proof: trailer')
    return values[0]

def uses_h3_engine(selector):
    return selector.split('::', 1)[0] == H3_ENGINE_TEST

def run():
    explicit = os.environ.get('PROOF_SELECTORS', '')
    message = subprocess.check_output(['git', 'show', '-s', '--format=%B', 'HEAD'], text=True)
    chosen = selectors(explicit if explicit.strip() else trailer(message))
    deselect = deselections(os.environ.get('PROOF_DESELECT', ''))
    part = os.environ.get('FOCUSED_PART', '')
    chosen = for_part(chosen, part)
    if not chosen:
        print(f'focused proof: no selector for part {part!r}; nothing to run', flush=True)
        return 0
    reports = Path(os.environ['REPORT_DIR'])
    reports.mkdir(parents=True, exist_ok=True)
    if any(uses_h3_engine(selector) for selector in chosen):
        subprocess.run([*H3_ENGINE_LANE, 'setup'], check=True)
    failed = False
    for index, selector in enumerate(chosen):
        report = reports / f'proof-{index + 1}.xml'
        if KIND == 'python':
            command = pytest_command(selector, report, deselect)
            env = os.environ.copy()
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
        command = pytest_command('tests/a/test_g.py', 'r.xml', drop)
        self.assertEqual(command[-5:], ['--deselect', drop[0], '--deselect', drop[1], '--junitxml=r.xml'])
        self.assertEqual(command[:3], [sys.executable, '-m', 'pytest'])
        for value in ('-k x', 'tests/test_a.py\n--deselect=x', 'scripts/test_a.py::t[x]'):
            with self.subTest(value=value), self.assertRaises(ValueError): deselections(value)
    def test_own_job_files_split_by_part(self):
        own = 'tests/integrations/test_remote_machine_cpu.py'
        chosen = ['tests/a/test_x.py', own, f'{own}::test_y[p]', 'tests/b/test_z.py']
        self.assertEqual(for_part(chosen, ''), chosen)
        self.assertEqual(for_part(chosen, 'remote'), [own, f'{own}::test_y[p]'])
        self.assertEqual(for_part(chosen, 'main'), ['tests/a/test_x.py', 'tests/b/test_z.py'])
        self.assertEqual(for_part(['tests/a/test_x.py'], 'remote'), [])
        self.assertEqual(for_part([own], 'main'), [])
        self.assertEqual(for_part(chosen, 'other'), chosen)

    def test_trailer(self):
        self.assertEqual(trailer('Subject\n\nProof: one two\n'), 'one two')
        for message in ('Subject\n\nbody Proof: nope\n', 'Subject\n\nProof: a\nProof: b\n'):
            with self.assertRaises(ValueError): trailer(message)
    def test_node_selector_keeps_original_argv(self):
        for selector in ('tests/integrations/test_machine_provider_contract_cpu.py::test_x',
                         'tests/integrations/test_remote_machine_cpu.py::TestThing::test_y[param]',
                         'tests/test_example.py'):
            with self.subTest(selector=selector):
                self.assertIsNone(marker_override(selector))
                self.assertEqual(pytest_command(selector, 'r.xml'),
                                 [sys.executable, '-m', 'pytest', '-q', '-rA', selector, '--junitxml=r.xml'])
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

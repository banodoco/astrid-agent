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

def selectors(value):
    words = value.split()
    if not words:
        raise ValueError("empty Proof selector list")
    for word in words:
        if KIND == "python":
            pattern = r"tests/(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.py(?:::[A-Za-z0-9_][A-Za-z0-9_]*(?:\[[A-Za-z0-9_.-]+\])?)*"
        else:
            pattern = r"(?:src|config/vite|supabase/functions)/(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*\.test\.tsx?"
        if not re.fullmatch(pattern, word) or any(part in ('.', '..') for part in word.split('/')):
            raise ValueError(f"invalid selector: {word!r}")
    return words

def trailer(message):
    # git's trailer parser excludes lookalikes in the body and handles the final block.
    p = subprocess.run(['git', 'interpret-trailers', '--parse'], input=message, text=True, capture_output=True, check=True)
    values = [line[6:].strip() for line in p.stdout.splitlines() if line.lower().startswith('proof:')]
    if len(values) != 1:
        raise ValueError('expected exactly one Proof: trailer')
    return values[0]

def uses_h3_engine(selector):
    return selector.split('::', 1)[0] == H3_ENGINE_TEST

def run(*, exact_node_marker_override=True):
    explicit = os.environ.get('PROOF_SELECTORS', '')
    message = subprocess.check_output(['git', 'show', '-s', '--format=%B', 'HEAD'], text=True)
    chosen = selectors(explicit if explicit.strip() else trailer(message))
    reports = Path(os.environ['REPORT_DIR'])
    reports.mkdir(parents=True, exist_ok=True)
    if any(uses_h3_engine(selector) for selector in chosen):
        subprocess.run([*H3_ENGINE_LANE, 'setup'], check=True)
    failed = False
    for index, selector in enumerate(chosen):
        report = reports / f'proof-{index + 1}.xml'
        if KIND == 'python':
            pytest = [*H3_ENGINE_LANE, 'run'] if uses_h3_engine(selector) else [sys.executable, '-m', 'pytest']
            command = [*pytest, '-q', '-rA']
            # Clear default marker deselection only for this explicit node selector.
            if exact_node_marker_override and '::' in selector:
                command.extend(['-m', ''])
            command.extend([selector, f'--junitxml={report}'])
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
        for value in ('', '--help', '../tests/test_a.py', 'tests/../test_x.py', 'src/a.test.ts;touch', 'src/a.test.ts\n--help'):
            with self.subTest(value=value), self.assertRaises(ValueError): selectors(value)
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

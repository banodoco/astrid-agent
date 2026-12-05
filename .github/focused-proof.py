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

def run():
    explicit = os.environ.get('PROOF_SELECTORS', '')
    message = subprocess.check_output(['git', 'show', '-s', '--format=%B', 'HEAD'], text=True)
    chosen = selectors(explicit if explicit.strip() else trailer(message))
    reports = Path(os.environ['REPORT_DIR'])
    reports.mkdir(parents=True, exist_ok=True)
    failed = False
    for index, selector in enumerate(chosen):
        report = reports / f'proof-{index + 1}.xml'
        if KIND == 'python':
            command = [sys.executable, '-m', 'pytest', '-q', '-rA', selector, f'--junitxml={report}']
            # Proof-only route for the four existing DS-4 intents. The stock
            # pytest config deselects integration markers; exact node selection
            # must actually execute each original body without touching tests.
            if selector in {
                'tests/sdk/test_timeline_sync.py::test_record_saved_before_enrichment_failure',
                'tests/sdk/test_timeline_sync.py::test_conflict_packet_enrichment_runs_after_pending_record_is_saved',
                'tests/sdk/test_timeline_sync.py::test_final_conflict_saves_flight_and_dependent_suffix_as_separate_parts',
                'tests/sdk/test_timeline_open_commit_v2.py::test_fixed_list_does_not_recompute_after_conflict',
            }:
                command.extend(['-m', ''])
            env = os.environ.copy()
            # Proof-only source binding for the two DS-4 retry controls.
            # The stock checkout is already pinned and installed by the
            # workflow. Prioritize its module origins over site-packages.
            if selector in {
                'tests/sdk/test_timeline_retry.py::test_function_retry_saves_explicit_read_conflicts_in_record_and_packet',
                'tests/sdk/test_timeline_retry.py::test_explicit_read_change_after_refusal_requires_fresh_preview_before_commit',
            }:
                runtime = env['ASTRID_RUNTIME_CHECKOUT']
                env['PYTHONPATH'] = runtime + os.pathsep + env.get('PYTHONPATH', '')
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

if __name__ == '__main__':
    if sys.argv[1:] == ['--self-test']:
        unittest.main(argv=[sys.argv[0]])
    else:
        try: sys.exit(run())
        except (ValueError, subprocess.CalledProcessError) as exc:
            print(f'focused proof: {exc}', file=sys.stderr)
            sys.exit(1)

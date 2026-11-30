"""Keep the reusable update journey independent of any numbered release."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_update_journey_has_no_release_specific_names_or_pins():
    scripts = [p for p in (ROOT / 'scripts').glob('journey_update_*')
               if p.name != 'journey_update_rollback.py' and p.is_file()]
    tests = [p for p in (ROOT / 'tests').glob('test_journey_update_*.py')
             if p.name != 'test_journey_update_rollback.py']
    paths = scripts + tests + [ROOT / '.github/workflows/journey.yml',
             ROOT / 'scripts/journey_matrix.py', ROOT / 'scripts/journey_hosted_update.py',
             ROOT / 'tests/journey_update_fixtures.py',
             ROOT / 'docs/qualification/update-rollback-leg.md',
             ROOT / 'docs/qualification/update-forced-order.md',
             ROOT / 'docs/qualification/update-hosted-failure-injection.md',
             ROOT / 'tests/editing_conformance/app_open/project-snapshot.mts']
    # Construct the forbidden patterns so this guard does not itself contain them.
    digits = '(?:' + '|'.join(str(x) for x in (15, 16)) + ')'
    forbidden = re.compile(r'(?i)(?:journey_r' + digits + r'_|\br' + digits + r'\b|release[-_ /]?' + digits + r'\b)')
    violations = []
    for path in paths:
        assert path.is_file(), path
        in_example = False
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if line.strip() == '<!-- BEGIN RELEASE EXAMPLE -->':
                in_example = True
            elif line.strip() == '<!-- END RELEASE EXAMPLE -->':
                in_example = False
            elif not in_example and forbidden.search(line):
                violations.append(f'{path.relative_to(ROOT)}:{number}: {line}')
        assert not in_example, f'unclosed example block in {path}'
        assert not forbidden.search(path.name), path
    assert not violations, '\n'.join(violations)

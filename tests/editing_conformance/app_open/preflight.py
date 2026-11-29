"""Explicit dependency checks; also invoked independently for negative probes."""
import os
import subprocess
import sys
from pathlib import Path


def check(app: Path) -> None:
    if not app.is_dir():
        raise RuntimeError(f'App checkout missing: {app}')
    if not (app / 'node_modules').is_dir():
        raise RuntimeError(f'App node_modules missing: {app / "node_modules"}')
    node = os.environ.get('ASTRID_APP_NODE', '')
    if not node or not Path(node).is_absolute() or not Path(node).is_file():
        raise RuntimeError('ASTRID_APP_NODE must name an absolute Node executable')
    try:
        version = subprocess.run([node, '--version'], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as error:
        raise RuntimeError(f'Cannot run ASTRID_APP_NODE: {error}') from error
    if version != 'v20.19.4':
        raise RuntimeError(f'Node version must be v20.19.4; got {version}')
    for path in ('node_modules/.bin/tsx', 'tsconfig.json',
                 'src/tools/video-editor/data/typed/timelineBundle.ts',
                 'src/tools/video-editor/data/shotComposition.ts',
                 'src/tools/video-editor/testing/InMemoryDataProvider.ts',
                 'src/tools/video-editor/lib/timeline-data.ts'):
        if not (app / path).is_file():
            raise RuntimeError(f'App dependency missing: {app / path}')


if __name__ == '__main__':
    try:
        check(Path(sys.argv[1]))
    except (IndexError, RuntimeError) as error:
        print(error, file=sys.stderr)
        sys.exit(1)

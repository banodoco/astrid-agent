"""Explicit dependency checks; also invoked independently for negative probes."""
import shutil
import sys
from pathlib import Path


def check(app: Path) -> None:
    if not app.is_dir():
        raise RuntimeError(f'App checkout missing: {app}')
    if not (app / 'node_modules').is_dir():
        raise RuntimeError(f'App node_modules missing: {app / "node_modules"}')
    if not shutil.which('node'):
        raise RuntimeError('Node executable missing from PATH')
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

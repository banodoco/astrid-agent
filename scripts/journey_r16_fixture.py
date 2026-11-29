"""Save the row-4 three-media recipe through an installed Runtime's SDK."""
from __future__ import annotations

import json
import os
from pathlib import Path

if __package__:
    from . import ci_journey as journey
    from .journey_ur_stack import find_key, runtime_read
else:
    import ci_journey as journey
    from journey_ur_stack import find_key, runtime_read

SAVE_MEDIA = r'''
import json, sys
from astrid.sdk.timeline.api import Timeline
project, timeline, image, video, audio = sys.argv[1:]
def populate(t):
    t.add(image, at=0, hold=1, track="V1", id="image")
    t.add(video, at=1, track="V1", id="video")
    t.add(audio, at=0, track="A1", id="audio")
r = Timeline.open(project, timeline).commit(populate, label="R16 three media", idempotency_key="r16-three-media")
print(json.dumps({"committed": True, "result": str(r.get("summary") if isinstance(r, dict) else r)[:200]}))
'''


def save_fixture(version: dict, data: Path, evidence: Path, media: Path) -> dict:
    """Create and persist a fresh project with image, video and audio, then inspect it."""
    paths = [media / name for name in ('image.png', 'video.mkv', 'audio.wav')]
    if not all(path.is_file() and not path.is_symlink() for path in paths):
        raise ValueError('all three recipe media files must be present as regular files')
    evidence.mkdir(parents=True, exist_ok=True)
    project, timeline = 'r16-rollback-project', 'r16-rollback-timeline'
    journey.installed_cli(version, ['projects', 'create', project, '--name', project, '--json'], evidence, 'project.json')
    created = journey.installed_cli(version, ['timelines', 'create', '--project', project, '--slug', timeline,
                                               '--name', 'R16 rollback', '--json'], evidence, 'timeline.json')
    timeline_id = find_key(json.loads(created), ('timeline_id', 'id'))
    if not timeline_id:
        raise ValueError('installed Runtime returned no timeline identity')
    env = {key: value for key, value in os.environ.items() if key not in {'PYTHONPATH', 'PYTHONHOME'}}
    env.update(version['env'])
    output = journey.run([version['python'], '-I', '-c', SAVE_MEDIA, project, timeline, *map(str, paths)],
                         evidence / 'save-three-media.log', env=env, timeout=300)
    rows = [line for line in output.splitlines() if line.startswith('{')]
    if not rows or json.loads(rows[-1]).get('committed') is not True:
        raise RuntimeError('installed SDK did not report saving the three-media fixture')
    ids = {'timeline': timeline_id}
    read = runtime_read(data, project, timeline, ids)
    clips = read.get('parent_clips')
    if not isinstance(clips, list) or not {'image', 'video', 'audio'} <= {row.get('clip_id') for row in clips if isinstance(row, dict)}:
        raise RuntimeError('Runtime did not read back all three saved media clips')
    if not read.get('head_revision_id') or not read.get('head_content_digest'):
        raise RuntimeError('saved fixture has no revision or content digest')
    return {'project': project, 'timeline': timeline, 'ids': ids, 'read': read}

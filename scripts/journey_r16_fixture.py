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
# Seed the exact data-lane envelope from the row-4 recipe on the saved
# authoring checkout, then publish through the installed SDK's guarded path.
from astrid.sdk.timeline_checkout import Checkout
tl = Checkout.open(project, timeline)
tl.bundle['parent']['config']['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
receipt = tl.publish("R16 row 4 bundle", idempotency_key="r16-row4-bundle")
print(json.dumps({"committed": True, "receipt": receipt}, default=str))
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
    result = json.loads(rows[-1]) if rows else {}
    if result.get('committed') is not True or not isinstance(result.get('receipt'), dict) or not result['receipt'].get('new_head'):
        raise RuntimeError('installed SDK did not report the saved bundle revision')
    ids = {'timeline': timeline_id}
    read = runtime_read(data, project, timeline, ids)
    clips = read.get('parent_clips')
    if not isinstance(clips, list) or not {'image', 'video', 'audio'} <= {row.get('clip_id') for row in clips if isinstance(row, dict)}:
        raise RuntimeError('Runtime did not read back all three saved media clips')
    if not read.get('head_revision_id') or not read.get('head_content_digest'):
        raise RuntimeError('saved fixture has no revision or content digest')
    if read['head_revision_id'] != result['receipt']['new_head']:
        raise RuntimeError('saved fixture readback differs from published revision')
    return {'project': project, 'timeline': timeline, 'ids': ids, 'read': read}

MOVE_CLIP = r'''
import json, sys
from astrid.sdk.timeline.api import Timeline
project, timeline, clip, start, key = sys.argv[1:]
r = Timeline.open(project, timeline).commit(lambda t: t.clip(clip).on(float(start)),
                                             label="R16 move video", idempotency_key=key)
# Seed the exact data-lane envelope from the row-4 recipe on the saved
# authoring checkout, then publish through the installed SDK's guarded path.
from astrid.sdk.timeline_checkout import Checkout
tl = Checkout.open(project, timeline)
tl.bundle['parent']['config']['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
receipt = tl.publish("R16 row 4 bundle", idempotency_key="r16-row4-bundle")
print(json.dumps({"committed": True, "receipt": receipt}, default=str))
'''


def move_video(version: dict, data: Path, evidence: Path, fixture: dict, *, start_seconds: int, key: str) -> dict:
    """Move the saved video and verify a new Runtime revision and its actual position."""
    from fractions import Fraction
    if type(start_seconds) is not int or start_seconds < 0 or not isinstance(key, str) or not key:
        raise ValueError('video move needs a nonnegative integer position and a unique key')
    before = runtime_read(data, fixture['project'], fixture['timeline'], fixture['ids'])
    env = {k: v for k, v in os.environ.items() if k not in {'PYTHONPATH', 'PYTHONHOME'}}
    env.update(version['env'])
    output = journey.run([version['python'], '-I', '-c', MOVE_CLIP, fixture['project'], fixture['timeline'],
                          'video', str(start_seconds), key], evidence / f'move-video-{start_seconds}.log',
                         env=env, timeout=300)
    rows = [line for line in output.splitlines() if line.startswith('{')]
    if not rows or json.loads(rows[-1]).get('committed') is not True:
        raise RuntimeError('installed SDK did not report the move')
    after = runtime_read(data, fixture['project'], fixture['timeline'], fixture['ids'])
    if (not after.get('head_revision_id') or after['head_revision_id'] == before.get('head_revision_id')
            or not after.get('head_content_digest') or after['head_content_digest'] == before.get('head_content_digest')):
        raise RuntimeError('the move did not produce a new saved revision and digest')
    video = [clip for clip in after.get('parent_clips', []) if clip.get('clip_id') == 'video']
    if len(video) != 1 or not isinstance(video[0].get('start'), list) or len(video[0]['start']) != 2:
        raise RuntimeError('the saved video placement is missing')
    value = video[0]['start']
    try:
        matches = all(type(item) is int for item in value) and Fraction(value[0], value[1]) == start_seconds
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        matches = False
    if not matches:
        raise RuntimeError('the saved video placement does not match the edit')
    return after

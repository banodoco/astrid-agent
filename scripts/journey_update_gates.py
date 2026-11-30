"""Early-stage receipt gates; later stages intentionally have no gate yet."""
from .journey_update_start import admit_served_manifest


def admission(receipt):
    try:
        stage = receipt['stages'][-1]
        if stage['stage'] != 'admission':
            raise ValueError('wrong stage')
        admitted = admit_served_manifest(stage['manifest'].encode('utf-8'),
                                         served_app_sha=stage['served_app_sha'])
        if stage['installed'] != admitted:
            raise ValueError('installed identity differs from admitted identity')
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        return [f'invalid admission: {exc}']
    return []


def fixture(receipt):
    try:
        stage = receipt['stages'][-1]
        if stage['stage'] != 'fixture':
            raise ValueError('wrong stage')
        if any(not isinstance(stage[key], str) or not stage[key]
               for key in ('project', 'timeline', 'revision', 'digest')):
            raise ValueError('missing project, timeline, revision or digest')
        if not isinstance(stage['media'], list) or sorted(stage['media']) != ['audio', 'image', 'video']:
            raise ValueError('three distinct media types are required')
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        return [f'invalid fixture: {exc}']
    return []

import hashlib
import json
import math

import pytest

from astrid.core.rendering.contracts import FrameWindow
from astrid.core.rendering.service import RenderService
from astrid.packs.rendering.rendering.renderers.remotion.run import _stage_effect_assets_for_timeline
from astrid.packs.rendering.rendering.renderers.threejs.run import _support_reasons
from astrid.packs.rendering.shared.live_scenes.maple import prepare_maple
from astrid.packs.rendering.shared.live_scenes.package import validate_package


def _digest(data: bytes) -> str:
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def _package(html: str = '<html></html>') -> dict:
    html_bytes = html.encode('utf-8')
    body = {
        'manifest': {'formatVersion': 1, 'entry': 'scene.html', 'duration': 100, 'authoredFps': 30},
        'entry': {
            'object_id': 'entry-object',
            'digest': _digest(html_bytes),
            'media_type': 'text/html',
            'size': len(html_bytes),
            'filename': 'scene.html',
        },
        'assets': [],
    }
    package_body = json.dumps(body, separators=(',', ':'), ensure_ascii=False)
    revision = _digest(package_body.encode('utf-8'))
    return {
        'revision': revision,
        'source': {'objectId': 'package-object', 'revision': revision},
        'packageBody': package_body,
        'html': html,
    }


PACKAGE = _package()


def _with_body(package: dict, body: dict) -> dict:
    package_body = json.dumps(body, separators=(',', ':'), ensure_ascii=False)
    revision = _digest(package_body.encode('utf-8'))
    return {
        **package,
        'revision': revision,
        'source': {**package['source'], 'revision': revision},
        'packageBody': package_body,
    }


def test_nonzero_window_preserves_scene_revision_and_advances_source_rate():
    clip = {'id':'c', 'clipType':'haus.astrid.liveScene', 'at':2, 'from':55, 'to':75, 'speed':2, 'track':'v', 'app':{'liveScene':PACKAGE}}
    config = {'tracks':[{'id':'v','kind':'visual'}], 'clips':[clip]}
    sliced = RenderService._window_timeline(config, FrameWindow(start_frame=180, end_frame=195, fps_rational=(30,1)))
    rendered = sliced['clips'][0]
    assert rendered['from'] == 63
    assert rendered['to'] == 64
    assert rendered['at'] == 0
    assert rendered['app']['liveScene'] is PACKAGE
    assert clip['from'] == 55
    assert RenderService._clip_end(clip, clip_start=RenderService._timeline_number(2,'at')) == 12


@pytest.mark.parametrize('field,value', [('formatVersion',2), ('entry','../escape.html'), ('duration',math.nan), ('authoredFps',False)])
def test_package_validation_errors(field,value):
    body = json.loads(PACKAGE['packageBody'])
    body['manifest'][field] = value
    with pytest.raises(ValueError):
        validate_package(_with_body(PACKAGE, body))


def test_valid_package_acceptance():
    validate_package(PACKAGE)


@pytest.mark.parametrize('assets', [None, {}, [{'object_id': 'extra'}]])
def test_prepared_scene_rejects_nonempty_or_missing_asset_contract(assets):
    body = json.loads(PACKAGE['packageBody'])
    body['assets'] = assets
    with pytest.raises(ValueError, match='empty array'):
        validate_package(_with_body(PACKAGE, body))


def test_entry_path_can_differ_from_uploaded_filename():
    body = json.loads(PACKAGE['packageBody'])
    body['manifest']['entry'] = 'src/index.html'
    body['entry']['filename'] = 'index.html'
    validate_package(_with_body(PACKAGE, body))


def test_manifest_only_package_body_change_is_rejected():
    body = json.loads(PACKAGE['packageBody'])
    body['manifest']['duration'] = 101
    changed = {**PACKAGE, 'packageBody': json.dumps(body, separators=(',', ':'))}
    with pytest.raises(ValueError, match='packageBody digest'):
        validate_package(changed)


def test_same_length_wrong_html_body_is_rejected():
    assert len('<html></html>') == len('<body></body>')
    with pytest.raises(ValueError, match='entry digest'):
        validate_package({**PACKAGE, 'html': '<body></body>'})


def test_package_source_revision_mismatch_is_rejected():
    with pytest.raises(ValueError, match='package/source revision'):
        validate_package({**PACKAGE, 'source': {**PACKAGE['source'], 'revision': 'sha256:' + '0' * 64}})


@pytest.mark.parametrize('field,message', [('digest', 'entry digest'), ('size', 'entry size')])
def test_entry_digest_or_size_mismatch_is_rejected(field, message):
    body = json.loads(PACKAGE['packageBody'])
    body['entry'][field] = _digest(b'other') if field == 'digest' else body['entry']['size'] + 1
    with pytest.raises(ValueError, match=message):
        validate_package(_with_body(PACKAGE, body))


def test_backend_admits_valid_source_and_fails_missing_source():
    clip = {'id':'c','clipType':'haus.astrid.liveScene','at':0,'hold':1,'track':'v','app':{'liveScene':PACKAGE}}
    config = {'tracks':[{'id':'v','kind':'visual'}], 'clips':[clip], 'theme_overrides':{'visual':{'canvas':{'width':320,'height':180,'fps':30}}}}
    assert _support_reasons(config) == []
    clip['app'] = {}
    assert any('invalid live scene' in reason for reason in _support_reasons(config))


def test_maple_adapter_rejects_unrecognized_source():
    with pytest.raises(ValueError, match='anchor changed'):
        prepare_maple('<html></html>')


def test_composition_clip_admission_does_not_weaken_standard_remotion(tmp_path):
    config = {'clips':[{'id':'c','clipType':'haus.astrid.liveScene','app':{'liveScene':PACKAGE}}]}
    options = {'project_dir':tmp_path,'theme_path':None,'render_hash':'fixture'}
    with pytest.raises(ValueError, match='unregistered effect'):
        _stage_effect_assets_for_timeline(config, **options)
    result = _stage_effect_assets_for_timeline(config, **options, composition_clip_types=frozenset({'haus.astrid.liveScene'}))
    assert result['effects'] == []
    config['clips'].append({'id':'unknown','clipType':'not-an-effect'})
    with pytest.raises(ValueError, match='not-an-effect'):
        _stage_effect_assets_for_timeline(config, **options, composition_clip_types=frozenset({'haus.astrid.liveScene'}))


# -- ref-only scenes: readers, renderer and archive accept them before any writer emits one ------------

from types import SimpleNamespace

from astrid.packs.rendering.actions.render.managed_timeline import (
    ManagedRenderValidationError,
    _resolve_ref_only_worlds,
)
from astrid.packs.rendering.shared.live_scenes.package import is_ref_scene
from astrid.packs.rendering.shared.live_scenes.ref import SceneRefusal, resolve_ref_scene, resolve_ref_scenes


def _ref_fixture(html: str = '<html>ref</html>'):
    """A ref-only scene, the bytes it names, and the inline package those bytes make."""
    html_bytes = html.encode('utf-8')
    entry_id = _digest(html_bytes)
    body = {
        'manifest': {'formatVersion': 1, 'entry': 'scene.html', 'duration': 100, 'authoredFps': 30},
        'entry': {'object_id': entry_id, 'digest': entry_id, 'media_type': 'text/html',
                  'size': len(html_bytes), 'filename': 'scene.html'},
        'assets': [],
    }
    package_body = json.dumps(body, separators=(',', ':'), ensure_ascii=False)
    package_bytes = package_body.encode('utf-8')
    revision = _digest(package_bytes)
    scene = {
        'revision': revision,
        'source': {'objectId': revision, 'revision': revision},
        'package': {'object_id': revision, 'digest': revision, 'size': len(package_bytes)},
        'entry': {'object_id': entry_id, 'digest': entry_id, 'size': len(html_bytes),
                  'media_type': 'text/html', 'filename': 'scene.html'},
        'params': {'duration': 100, 'authoredFps': 30},
    }
    inline = {'revision': revision, 'source': dict(scene['source']), 'packageBody': package_body, 'html': html}
    return scene, {revision: package_bytes, entry_id: html_bytes}, inline


class _Store:
    """Project-scoped objects, as the Runtime lists them, plus a realm-wide byte read."""

    def __init__(self, objects, *, project='project', elsewhere=None):
        self.objects, self.project, self.elsewhere = dict(objects), project, dict(elsewhere or {})
        self.reads = []
        store = self

        class Media:
            def show(self, project, ref):
                row = store.objects.get(ref) if project == store.project else None
                if row is None:
                    return SimpleNamespace(ok=False, data=None)
                return SimpleNamespace(ok=True, data={'object_id': ref, 'digest': ref, 'size': len(row)})

            def read_bytes(self, object_id):
                store.reads.append(object_id)
                if object_id in store.objects:
                    return store.objects[object_id]
                return store.elsewhere[object_id]

        self.media = Media()


def test_ref_scene_resolves_to_the_inline_package_the_renderer_executes():
    scene, objects, inline = _ref_fixture()
    assert is_ref_scene(scene) and not is_ref_scene(inline)
    resolved = resolve_ref_scene(scene, project='project', client=_Store(objects))
    assert resolved == inline
    validate_package(resolved)


def test_unresolved_ref_scene_is_refused_by_the_package_boundary_not_accepted_blind():
    scene, _objects, _inline = _ref_fixture()
    with pytest.raises(ValueError, match='ref-only scene has not been resolved'):
        validate_package(scene)
    clip = {'id': 'c', 'clipType': 'haus.astrid.liveScene', 'at': 0, 'hold': 1, 'track': 'v', 'app': {'liveScene': scene}}
    reasons = _support_reasons({'tracks': [{'id': 'v', 'kind': 'visual'}], 'clips': [clip],
                                'theme_overrides': {'visual': {'canvas': {'width': 320, 'height': 180, 'fps': 30}}}})
    assert any('invalid live scene' in reason and 'not been resolved' in reason for reason in reasons)


def test_ref_scene_survives_window_slicing_untouched():
    scene, _objects, _inline = _ref_fixture()
    clip = {'id': 'c', 'clipType': 'haus.astrid.liveScene', 'at': 2, 'from': 55, 'to': 75, 'speed': 2,
            'track': 'v', 'app': {'liveScene': scene}}
    sliced = RenderService._window_timeline({'tracks': [{'id': 'v', 'kind': 'visual'}], 'clips': [clip]},
                                            FrameWindow(start_frame=180, end_frame=195, fps_rational=(30, 1)))
    assert sliced['clips'][0]['app']['liveScene'] is scene
    assert (sliced['clips'][0]['from'], sliced['clips'][0]['to']) == (63, 64)


def test_missing_object_is_an_explicit_refusal_not_an_empty_scene():
    scene, objects, _inline = _ref_fixture()
    for victim in (scene['package']['object_id'], scene['entry']['object_id']):
        store = _Store({key: value for key, value in objects.items() if key != victim})
        with pytest.raises(SceneRefusal, match='does not exist') as error:
            resolve_ref_scene(scene, project='project', client=store)
        assert error.value.reason == 'missing' and victim in str(error.value)


@pytest.mark.parametrize('which', ['package', 'entry'])
def test_corrupt_object_is_an_explicit_refusal_not_a_fallback(which):
    scene, objects, _inline = _ref_fixture()
    victim = scene[which]['object_id']
    objects[victim] = objects[victim][:-1] + b'!'  # same size, wrong bytes
    with pytest.raises(SceneRefusal, match='declared digest') as error:
        resolve_ref_scene(scene, project='project', client=_Store(objects))
    assert error.value.reason == 'corrupt'


def test_object_of_another_project_is_an_explicit_refusal():
    scene, objects, _inline = _ref_fixture()
    other = _Store({}, project='other-project', elsewhere=objects)
    with pytest.raises(SceneRefusal, match='another project') as error:
        resolve_ref_scene(scene, project='project', client=other)
    assert error.value.reason == 'foreign_project'
    # The same bytes held by the wrong project's listing never render for this one.
    holder = _Store(objects, project='other-project')
    with pytest.raises(SceneRefusal) as error:
        resolve_ref_scene(scene, project='project', client=holder)
    assert error.value.reason == 'foreign_project'


def test_declared_params_must_match_the_package_they_reference():
    scene, objects, _inline = _ref_fixture()
    scene['params'] = {'duration': 99, 'authoredFps': 30}
    with pytest.raises(SceneRefusal) as error:
        resolve_ref_scene(scene, project='project', client=_Store(objects))
    assert error.value.reason == 'mismatch'


@pytest.mark.parametrize('mutate', [
    lambda s: s.update(extra=1),
    lambda s: s.pop('params'),
    lambda s: s['params'].update(duration=math.nan),
    lambda s: s['params'].update(authoredFps=True),
    lambda s: s['entry'].update(media_type='text/plain'),
    lambda s: s['entry'].update(object_id='sha256:' + '0' * 64),
    lambda s: s['package'].update(size=-1),
    lambda s: s['source'].update(objectId='elsewhere'),
    lambda s: s.update(revision='sha256:' + '0' * 64),
])
def test_malformed_ref_scene_is_refused_before_any_object_is_read(mutate):
    scene, objects, _inline = _ref_fixture()
    mutate(scene)
    store = _Store(objects)
    with pytest.raises(SceneRefusal) as error:
        resolve_ref_scene(scene, project='project', client=store)
    assert error.value.reason == 'malformed' and store.reads == []


def test_legacy_inline_world_passes_the_managed_render_boundary_as_the_same_object():
    clip = {'id': 'legacy', 'clipType': 'haus.astrid.liveScene', 'at': 0, 'hold': 1, 'track': 'v',
            'app': {'liveScene': PACKAGE}}
    config = {'tracks': [{'id': 'v', 'kind': 'visual'}], 'clips': [clip]}

    class Untouchable:
        def __getattr__(self, name):
            raise AssertionError('a legacy inline world must not read any project object')

    assert resolve_ref_scenes(config, project='project', client=Untouchable()) is config
    assert _resolve_ref_only_worlds(config, project_id='project', client=Untouchable()) is config
    assert json.dumps(config, sort_keys=True) == json.dumps({'tracks': config['tracks'], 'clips': [clip]}, sort_keys=True)


def test_managed_render_expands_only_ref_only_worlds_and_keeps_authored_config_intact():
    scene, objects, inline = _ref_fixture()
    legacy = {'id': 'legacy', 'clipType': 'haus.astrid.liveScene', 'track': 'v', 'at': 0, 'hold': 1, 'app': {'liveScene': PACKAGE}}
    ref = {'id': 'ref', 'clipType': 'haus.astrid.liveScene', 'track': 'v', 'at': 1, 'hold': 1, 'app': {'liveScene': scene}}
    config = {'tracks': [{'id': 'v', 'kind': 'visual'}], 'clips': [legacy, ref]}
    before = json.dumps(config, sort_keys=True)
    expanded = _resolve_ref_only_worlds(config, project_id='project', client=_Store(objects))
    assert expanded['clips'][0] is legacy
    assert expanded['clips'][1]['app']['liveScene'] == inline
    assert json.dumps(config, sort_keys=True) == before
    for clip in expanded['clips']:
        validate_package(clip['app']['liveScene'])


@pytest.mark.parametrize('reason,drop', [('missing', True), ('corrupt', False)])
def test_managed_render_refuses_a_bad_world_by_clip_and_never_renders_a_substitute(reason, drop):
    scene, objects, _inline = _ref_fixture()
    victim = scene['entry']['object_id']
    if drop:
        del objects[victim]
    else:
        objects[victim] = b'<html>other</html>'
    clip = {'id': 'ref', 'clipType': 'haus.astrid.liveScene', 'track': 'v', 'at': 0, 'hold': 1, 'app': {'liveScene': scene}}
    with pytest.raises(ManagedRenderValidationError, match="clip 'ref'") as error:
        _resolve_ref_only_worlds({'clips': [clip]}, project_id='project', client=_Store(objects))
    assert error.value.details['validator'] == 'prepared_live_scene_ref'

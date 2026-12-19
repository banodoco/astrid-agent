"""CC-14 runs real initialized H3 and its Comfy CPU sampler; no model downloads."""
import json
import os
from pathlib import Path

import pytest
import yaml

from astrid.packs.h3_av.shared.contributions import ProviderContribution, assemble_snapshot
from astrid.packs.h3_av.shared.pack_testkit import measure

pytestmark = pytest.mark.engine_deps
ROOT = Path(__file__).resolve().parents[3]
ADAPTER = ROOT / 'tests/fixtures/h3_testkit/contributions.py'


def snapshot(surfaces=(), *, cost=0, runtime_hooks=(), id='fixture.measurement'):
    fields = yaml.safe_load((ROOT / 'tests/fixtures/h3_provider/conditioning.yaml').read_text())
    for key in ('api', 'summary', 'example', 'version', 'effects'):
        fields.pop(key)
    fields['sockets'] = ['model']
    fields['actions'] = []
    fields['nodes'] = []
    fields['capabilities'] = {id: fields['capabilities']['fixture.tint']}
    fields['footprint'] = {'writes': [{'surface': surface, 'mode': 'chain'} for surface in surfaces],
                           'requirements': [], 'refuses': [], 'cost': cost, 'runtime_hooks': list(runtime_hooks)}
    provider = ProviderContribution(id, 1, {'pack': 'fixture', 'version': '1', 'digest': 'a' * 64}, fields)
    return assemble_snapshot({}, [provider], selected=[id])


def run(tmp_path, builder, surfaces=(), *, cost=0, runtime_hooks=(), receipt=False):
    output = tmp_path / 'receipt.json' if receipt else None
    result = measure(snapshot(surfaces, cost=cost, runtime_hooks=runtime_hooks), {'fixture.measurement': f'{ADAPTER}:{builder}'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch', receipt=output)
    return result, output


def test_real_tiny_h3_one_euler_step_and_receipt(tmp_path):
    result, receipt = run(tmp_path, 'matching', ['wrapper:diffusion_model/fixture'], receipt=True)
    assert result['status'] == 'verified compiles', result['findings']
    assert result['observed']['model_calls'] == 1
    assert result['observed']['conditioning_keys'] == ['fixture_hint']
    assert result['observed']['output_shapes'] == [[1, 24, 1, 2, 2], [1, 32, 2, 1]]
    assert result['observed']['surfaces'] == ['wrapper:diffusion_model/fixture']
    assert json.loads(receipt.read_text()) == result
    assert result['snapshot_digest'] == snapshot(['wrapper:diffusion_model/fixture']).digest


@pytest.mark.parametrize(('builder', 'finding'), [
    ('hidden_wrapper', 'undeclared surface: wrapper:diffusion_model/hidden'),
    ('class_patch', 'global patch: comfy.ldm.minimax.model.MiniMaxH3Model.fixture_global'),
    ('transient_class_patch', 'global patch: comfy.ldm.minimax.model.MiniMaxH3Model.fixture_global'),
    ('null_class_patch', 'global patch: comfy.ldm.minimax.model.MiniMaxH3Model.fixture_global'),
    ('module_patch', 'global patch: comfy.ldm.minimax.model.FRAME_RESCALE'),
    ('null_module_patch', 'global patch: comfy.ldm.minimax.model.fixture_global'),
    ('outside_write', 'write outside managed scratch:'),
    ('noise_mask', 'forbidden latent write: noise_mask'),
    ('environment', 'environment read: H3_FIXTURE_SECRET'),
    ('user_folder', 'user-folder read:'),
])
def test_exact_forbidden_findings_and_no_verified_receipt(tmp_path, builder, finding):
    result, receipt = run(tmp_path, builder, receipt=True)
    assert result['status'] == 'refused'
    assert any(row.startswith(finding) for row in result['findings']), result
    assert not receipt.exists()
    assert not (tmp_path / 'escaped.txt').exists()


def test_environment_key_enumeration_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv('H3_TESTKIT_FIXTURE_KEY', 'fixture-value')
    result, receipt = run(tmp_path, 'environment_keys', receipt=True)
    assert result['status'] == 'refused'
    assert 'environment read: H3_TESTKIT_FIXTURE_KEY' in result['findings']
    assert not receipt.exists()


@pytest.mark.parametrize(('builder', 'surfaces'), [
    ('runtime_wrappers', ['wrapper:prepare_sampling/install', 'wrapper:sampler_sample/runtime']),
    ('weight_patch', ['weights:diffusion_model.video_patch_proj.weight']),
    ('object_patch', ['object_patch:diffusion_model.sigma_shift_audio']),
    ('null_instance_patch', ['object_patch:diffusion_model.fixture_optional']),
    ('mask_function', ['denoise_mask_fn']),
    ('forward_hook', ['forward_hook:diffusion_model.blocks.0']),
    ('replace_patch', ["patch_replace:dit/('double_block', 0)"]),
])
def test_each_real_patch_surface_matches_declaration(tmp_path, builder, surfaces):
    result, _ = run(tmp_path, builder, surfaces, runtime_hooks=(['wrapper:sampler_sample/runtime'] if builder == 'runtime_wrappers' else []))
    assert result['status'] == 'verified compiles', result
    assert result['observed']['surfaces'] == sorted(surfaces)


def test_runtime_sampler_wrapper_cannot_hide(tmp_path):
    result, _ = run(tmp_path, 'runtime_wrappers', ['wrapper:prepare_sampling/install'])
    assert 'undeclared surface: wrapper:sampler_sample/runtime' in result['findings']


def test_runtime_prepare_sampling_wrapper_matches_declaration(tmp_path):
    runtime = 'wrapper:prepare_sampling/runtime'
    outer = 'wrapper:outer_sample/install'
    result, _ = run(tmp_path / 'declared', 'runtime_prepare_wrapper', [outer, runtime], runtime_hooks=[runtime])
    assert result['status'] == 'verified compiles', result
    assert result['observed']['surfaces'] == [outer, runtime]
    assert result['observed']['runtime_hooks'] == [runtime]

    result, receipt = run(tmp_path / 'hidden', 'runtime_prepare_wrapper', [outer], receipt=True)
    assert result['status'] == 'refused'
    assert f'undeclared runtime hook: {runtime}' in result['findings']
    assert f'undeclared surface: {runtime}' in result['findings']
    assert not receipt.exists()


def test_extra_real_calls_are_measured(tmp_path):
    result, _ = run(tmp_path, 'extra_call', ['wrapper:diffusion_model/twice'])
    assert 'model-call count: declared 1.0, observed 2' in result['findings'] or 'model-call count: declared 1, observed 2' in result['findings']
    result, _ = run(tmp_path, 'extra_call', ['wrapper:diffusion_model/twice'], cost=1)
    assert result['status'] == 'verified compiles', result
    assert result['observed']['model_calls'] == 2


def test_registered_routes_recorded_and_unreachable_on_worker(tmp_path):
    result, _ = run(tmp_path, 'routes')
    assert result['status'] == 'verified compiles', result
    assert result['observed']['http_routes'] == ['GET /fixture']
    assert result['observed']['worker_routes_reachable'] is False


def test_direct_tensor_write_is_measured(tmp_path):
    result, _ = run(tmp_path, 'direct_weight', ['weights:diffusion_model.video_patch_proj.weight'])
    assert result['status'] == 'verified compiles', result


def test_direct_core_call_cannot_hide_from_count(tmp_path):
    result, _ = run(tmp_path, 'direct_extra_call', ['wrapper:diffusion_model/direct'])
    assert result['observed']['model_calls'] == 2
    assert result['status'] == 'refused'


def test_http_dependency_refused(tmp_path):
    result, _ = run(tmp_path, 'route_dependency')
    assert 'forbidden external effect: socket.connect' in result['findings']


def combined_snapshot(first_surfaces=()):
    one = snapshot(first_surfaces, id='fixture.one')
    two = snapshot(['wrapper:diffusion_model/other'], id='fixture.two')
    providers = []
    for admitted in (one, two):
        entry = admitted.as_dict()['providers'][0]
        providers.append(ProviderContribution(entry['id'], entry['api'], entry['provenance'], entry['fields']))
    return assemble_snapshot({}, providers, selected=['fixture.one', 'fixture.two'])


def test_contribution_cannot_hide_behind_other_declaration(tmp_path):
    combined = combined_snapshot()
    result = measure(combined, {'fixture.one': f'{ADAPTER}:masquerade', 'fixture.two': f'{ADAPTER}:other'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch')
    assert result['status'] == 'refused'
    assert 'fixture.one: undeclared surface: wrapper:diffusion_model/other' in result['findings']
    assert len(result['individual_measurements']) == 2


def test_matching_contribution_combination_gets_verified_receipt(tmp_path):
    surfaces = ['wrapper:diffusion_model/fixture', 'wrapper:diffusion_model/other']
    combined = combined_snapshot(surfaces[:1])
    receipt = tmp_path / 'receipt.json'
    result = measure(combined, {'fixture.one': f'{ADAPTER}:matching', 'fixture.two': f'{ADAPTER}:other'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch', receipt=receipt)
    assert result['status'] == 'verified compiles', result['findings']
    assert result['selected'] == ['fixture.one', 'fixture.two']
    assert result['observed']['surfaces'] == surfaces
    assert result['observed']['model_calls'] == 1
    assert [probe['selected'] for probe in result['individual_measurements']] == [['fixture.one'], ['fixture.two']]
    assert [probe['observed']['surfaces'] for probe in result['individual_measurements']] == [[surface] for surface in surfaces]
    assert json.loads(receipt.read_text()) == result


def test_weight_wildcard_never_hides_an_unmeasured_key(tmp_path):
    result, _ = run(tmp_path, 'weight_patch', ['weights:*'])
    assert 'undeclared surface: weights:diffusion_model.video_patch_proj.weight' in result['findings']
    assert 'unobserved declared surface: weights:*' in result['findings']


def test_existing_receipt_cannot_be_reused_for_another_attempt(tmp_path):
    receipt = tmp_path / 'receipt.json'
    receipt.write_text('prior evidence')
    with pytest.raises(FileExistsError, match='receipts are immutable'):
        run(tmp_path, 'hidden_wrapper', receipt=True)
    assert receipt.read_text() == 'prior evidence'


def test_builder_selection_must_equal_frozen_selection(tmp_path):
    with pytest.raises(ValueError, match='exactly match the admitted selection'):
        measure(snapshot(), {}, engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']),
                scratch=tmp_path / 'scratch')
    assert not (tmp_path / 'scratch').exists()


@pytest.mark.parametrize(('builder', 'surfaces', 'expected'), [
    ('private_forward', [], 'refused'),
    ('private_forward', ['object_patch:diffusion_model._forward'], 'verified compiles'),
    ('private_forward_patcher', ['object_patch:diffusion_model._forward'], 'verified compiles'),
    ('instance_class', [], 'refused'),
    ('instance_class', ['object_patch:diffusion_model.video_patch_proj'], 'verified compiles'),
    ('replace_module', [], 'refused'),
    ('ordinary_replace', [], 'refused'),
    ('ordinary_replace', ['object_patch:diffusion_model.video_patch_proj'], 'verified compiles'),
    ('base_model_method', [], 'refused'),
    ('base_model_method', ['object_patch:process_latent_out'], 'verified compiles'),
    ('plain_patcher_replace', [], 'refused'),
    ('plain_patcher_replace', ['object_patch:diffusion_model.video_patch_proj'], 'verified compiles'),
    ('global_forward_hook', [], 'refused'),
    ('static_route', [], 'verified compiles'),
    ('touch_inside', [], 'verified compiles'),
])
def test_review_model_route_and_hook_controls(tmp_path, builder, surfaces, expected):
    adapter = ADAPTER.with_name('review_regressions.py')
    receipt = tmp_path / 'receipt.json'
    result = measure(snapshot(surfaces), {'fixture.measurement': f'{adapter}:{builder}'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch', receipt=receipt)
    assert result['status'] == expected, result
    assert receipt.exists() == (expected == 'verified compiles')
    if expected == 'refused':
        paths = {'private_forward': 'diffusion_model._forward',
                 'base_model_method': 'process_latent_out',
                 'instance_class': 'diffusion_model.video_patch_proj',
                 'replace_module': 'diffusion_model.video_patch_proj',
                 'ordinary_replace': 'diffusion_model.video_patch_proj',
                 'plain_patcher_replace': 'diffusion_model.video_patch_proj'}
        if builder in paths:
            assert f'undeclared surface: object_patch:{paths[builder]}' in result['findings']
        if builder == 'global_forward_hook':
            assert 'unsupported global forward hook' in result['findings']
    if expected == 'verified compiles':
        assert result['observed']['surfaces'] == sorted(surfaces)
        assert result['observed']['model_calls'] == 1
    if builder == 'static_route':
        assert result['observed']['http_routes'] == ['STATIC /assets']


@pytest.mark.parametrize('builder', ['touch_outside', 'utime_outside'])
def test_review_metadata_write_refused_before_mutation(tmp_path, builder):
    target = tmp_path / 'existing.txt'
    target.write_text('preserve')
    os.utime(target, ns=(1_000_000_000, 1_000_000_000))
    before = target.stat()
    adapter = ADAPTER.with_name('review_regressions.py')
    receipt = tmp_path / 'receipt.json'
    result = measure(snapshot(), {'fixture.measurement': f'{adapter}:{builder}'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch', receipt=receipt)
    assert result['status'] == 'refused', result
    assert f'write outside managed scratch: {target}' in result['findings']
    assert target.stat().st_mtime_ns == before.st_mtime_ns
    assert target.read_text() == 'preserve'
    assert not receipt.exists()


def test_review_postponed_annotation_dataclass(tmp_path):
    adapter = ADAPTER.with_name('dataclass_adapter.py')
    result = measure(snapshot(), {'fixture.measurement': f'{adapter}:build'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch')
    assert result['status'] == 'verified compiles', result
    assert result['observed']['model_calls'] == 1
    assert result['observed']['surfaces'] == []


@pytest.mark.parametrize(('builder', 'surfaces', 'finding'), [
    ('global_pre_hook', [], 'unsupported global forward hook'),
    ('transient_global_hook', ['wrapper:diffusion_model/global-registration'], 'unsupported global forward hook'),
    ('replacement_and_other_write', ['object_patch:diffusion_model.video_patch_proj'],
     'undeclared surface: object_patch:diffusion_model.blocks.0._independent_write'),
    ('bind_dependency', [], 'forbidden external effect: socket.bind'),
])
def test_review_effects_cannot_hide_behind_replacement_or_lifetime(tmp_path, builder, surfaces, finding):
    adapter = ADAPTER.with_name('review_regressions.py')
    receipt = tmp_path / 'receipt.json'
    result = measure(snapshot(surfaces), {'fixture.measurement': f'{adapter}:{builder}'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch', receipt=receipt)
    assert result['status'] == 'refused', result
    assert finding in result['findings']
    assert not receipt.exists()


@pytest.mark.parametrize('builder', ['mixed_routes', 'utime_inside'])
def test_review_supplied_registry_and_scratch_controls(tmp_path, builder):
    adapter = ADAPTER.with_name('review_regressions.py')
    result = measure(snapshot(), {'fixture.measurement': f'{adapter}:{builder}'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch')
    assert result['status'] == 'verified compiles', result
    if builder == 'mixed_routes':
        assert result['observed']['http_routes'] == ['GET /fixture', 'STATIC /assets']
    assert result['observed']['worker_routes_reachable'] is False


@pytest.mark.parametrize('builder', ['utime_fd_outside', 'utime_relative_outside',
                                     'chmod_fd_outside', 'chmod_relative_outside'])
def test_review_metadata_descriptor_and_relative_writes_refused(tmp_path, builder):
    target = tmp_path / 'existing.txt'
    target.write_text('preserve')
    target.chmod(0o644)
    os.utime(target, ns=(1_000_000_000, 1_000_000_000))
    before = target.stat()
    adapter = ADAPTER.with_name('review_regressions.py')
    receipt = tmp_path / 'receipt.json'
    result = measure(snapshot(), {'fixture.measurement': f'{adapter}:{builder}'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch', receipt=receipt)
    assert result['status'] == 'refused', result
    assert f'write outside managed scratch: {target}' in result['findings']
    assert target.stat().st_mtime_ns == before.st_mtime_ns
    assert target.stat().st_mode == before.st_mode
    assert not receipt.exists()


@pytest.mark.parametrize('builder', ['utime_fd_inside', 'utime_relative_inside',
                                     'chmod_fd_inside', 'chmod_relative_inside'])
def test_review_metadata_descriptor_and_relative_scratch_controls(tmp_path, builder):
    adapter = ADAPTER.with_name('review_regressions.py')
    result = measure(snapshot(), {'fixture.measurement': f'{adapter}:{builder}'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch')
    assert result['status'] == 'verified compiles', result
    assert result['observed']['surfaces'] == []


def test_review_local_hook_options_remain_one_hook_surface(tmp_path):
    adapter = ADAPTER.with_name('review_regressions.py')
    result = measure(snapshot(['forward_hook:diffusion_model.blocks.0']),
        {'fixture.measurement': f'{adapter}:local_hook_options'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch')
    assert result['status'] == 'verified compiles', result
    assert result['observed']['surfaces'] == ['forward_hook:diffusion_model.blocks.0']


@pytest.mark.parametrize(('builder', 'expected'), [('rename_outside', 'refused'), ('rename_inside', 'verified compiles')])
def test_review_rename_controls(tmp_path, builder, expected):
    adapter = ADAPTER.with_name('review_regressions.py')
    result = measure(snapshot(), {'fixture.measurement': f'{adapter}:{builder}'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch')
    assert result['status'] == expected, result
    assert not (tmp_path / 'escaped.txt').exists()
    if builder == 'rename_inside':
        assert (tmp_path / 'scratch/moved.txt').read_text() == 'managed'


def final_run(tmp_path, builder):
    adapter = ADAPTER.with_name('final_regressions.py')
    receipt = tmp_path / 'receipt.json'
    result = measure(snapshot(), {'fixture.measurement': f'{adapter}:{builder}'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch', receipt=receipt)
    return result, receipt


@pytest.mark.parametrize('builder', ['post_cfg_zero', 'cfg_function_identity', 'sigma_shift_option',
                                     'class_base_model', 'class_linear', 'changed_latent_input'])
def test_empty_footprint_with_changed_step_output_is_refused(tmp_path, builder):
    result, receipt = final_run(tmp_path, builder)
    assert result['status'] == 'refused', result
    assert 'output values changed with empty footprint' in result['findings']
    assert result['observed']['output_matches_baseline'] is False
    assert result['observed']['baseline_model_calls'] == 1
    assert not receipt.exists()
    if builder.startswith('class_'):
        expected = ('comfy.model_base.MiniMaxH3.process_latent_out' if builder == 'class_base_model'
                    else 'comfy.ops.disable_weight_init.Linear.forward')
        assert f'global patch: {expected}' in result['findings']


@pytest.mark.parametrize('builder', ['dirfd_open_outside', 'opener_outside'])
def test_dir_fd_write_outside_scratch_is_refused(tmp_path, builder):
    target = tmp_path / 'existing.txt'
    target.write_text('preserve')
    result, receipt = final_run(tmp_path, builder)
    assert result['status'] == 'refused', result
    assert f'write outside managed scratch: {target}' in result['findings']
    assert target.read_text() == 'preserve'
    assert not receipt.exists()


@pytest.mark.parametrize('builder', ['dirfd_open_inside', 'opener_inside'])
def test_dir_fd_write_inside_scratch_is_allowed(tmp_path, builder):
    result, receipt = final_run(tmp_path, builder)
    if builder == 'opener_inside':
        assert result['status'] == 'verified compiles', result
        assert result['findings'] == []
        assert (tmp_path / 'scratch/opener-invoked.txt').read_text() == 'called'
        assert (tmp_path / 'scratch/inside.txt').read_bytes() == b'ok'
        assert receipt.exists()
    else:
        assert result['status'] == 'verified compiles', result
        assert (tmp_path / 'scratch/inside.txt').read_bytes() == b'ok'
        assert receipt.exists()


def test_provider_own_route_table_is_recorded(tmp_path):
    result, _ = final_run(tmp_path, 'other_route_table_plain')
    assert result['status'] == 'verified compiles', result
    assert result['observed']['http_routes'] == ['GET /hidden']


def test_sqlite_connect_outside_scratch_is_refused(tmp_path):
    result, receipt = final_run(tmp_path, 'sqlite_outside')
    assert result['status'] == 'refused', result
    assert f'write outside managed scratch: {tmp_path / "cache.db"}' in result['findings']
    assert not (tmp_path / 'cache.db').exists()
    assert not receipt.exists()


@pytest.mark.parametrize(('builder', 'key'), [
    ('post_cfg_zero', 'sampler_post_cfg_function'),
    ('cfg_function_identity', 'sampler_cfg_function'),
    ('sigma_shift_option', 'minimax_h3_sigma_shift_audio'),
    ('pre_cfg_option', 'sampler_pre_cfg_function'),
    ('calc_cond_option', 'sampler_calc_cond_batch_function'),
    ('attention_option', 'optimized_attention_override'),
])
def test_unsupported_sampler_options_are_named(tmp_path, builder, key):
    result, receipt = final_run(tmp_path, builder)
    assert result['status'] == 'refused', result
    assert f'unsupported model option: {key}' in result['findings']
    assert not receipt.exists()


@pytest.mark.parametrize('builder', ['no_op', 'sqlite_inside'])
def test_empty_footprint_baseline_and_scratch_controls(tmp_path, builder):
    result, receipt = final_run(tmp_path, builder)
    assert result['status'] == 'verified compiles', result
    assert result['observed']['output_matches_baseline'] is True
    assert result['observed']['model_calls'] == result['observed']['baseline_model_calls'] == 1
    assert receipt.exists()


def third_review_run(tmp_path, builder):
    adapter = ADAPTER.with_name('third_review_regressions.py')
    receipt = tmp_path / 'receipt.json'
    result = measure(snapshot(), {'fixture.measurement': f'{adapter}:{builder}'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch', receipt=receipt)
    return result, receipt


@pytest.mark.parametrize('builder', [
    'home_listdir_omitted', 'home_listdir_dot', 'home_listdir_explicit',
    'home_scandir_omitted', 'home_scandir_dot', 'home_scandir_explicit',
    'home_path_stat', 'home_path_exists', 'home_path_lstat', 'home_path_is_file',
    'home_os_stat', 'home_os_access', 'home_readlink',
    'home_listxattr_omitted', 'home_listxattr_explicit', 'home_getxattr',
])
def test_user_folder_enumeration_and_metadata_refuse_exact_path(tmp_path, monkeypatch, builder):
    home = tmp_path / 'synthetic-home'
    home.mkdir()
    (home / 'marker').write_text('private bytes')
    os.setxattr(home / 'marker', 'user.h3_testkit', b'private metadata')
    (home / 'link').symlink_to(tmp_path / 'scratch/marker')
    monkeypatch.setenv('HOME', str(home))
    result, receipt = third_review_run(tmp_path, builder)
    target = (home if 'listdir' in builder or 'scandir' in builder or builder == 'home_listxattr_omitted' else
              home / ('link' if builder == 'home_readlink' else 'marker'))
    assert result['status'] == 'refused', result
    assert f'user-folder read: {target}' in result['findings'], result
    assert not any(row.startswith('environment read:') for row in result['findings']), result
    assert not receipt.exists()
    assert (home / 'marker').read_text() == 'private bytes'


@pytest.mark.parametrize('builder', ['inside_reads', 'ordinary_import', 'inside_xattrs'])
def test_ordinary_import_and_scratch_reads_remain_allowed(tmp_path, monkeypatch, builder):
    home = tmp_path / 'synthetic-home'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    result, receipt = third_review_run(tmp_path, builder)
    assert result['status'] == 'verified compiles', result
    assert result['findings'] == []
    assert result['observed']['surfaces'] == []
    assert result['observed']['model_calls'] == result['observed']['baseline_model_calls'] == 1
    assert result['observed']['output_matches_baseline'] is True
    assert json.loads(receipt.read_text()) == result
    if builder == 'inside_reads':
        observed = json.loads((tmp_path / 'scratch/observed.json').read_text())
        assert observed['read'] == 'inside'
        assert observed['sizes'] == [6, 6, 6, 6]
        assert observed['exists'] is observed['is_file'] is observed['access'] is True
        assert all('marker' in names for kind in ('listdir', 'scandir') for names in observed[kind])
    if builder == 'inside_xattrs':
        assert (tmp_path / 'scratch/observed.txt').read_text() == 'inside'


@pytest.mark.parametrize('builder', ['relative_symlink_inside', 'relative_symlink_dirfd_inside'])
def test_relative_symlink_target_is_relative_to_link_location(tmp_path, monkeypatch, builder):
    external_cwd = tmp_path / 'external-cwd'
    external_cwd.mkdir()
    monkeypatch.chdir(external_cwd)
    result, receipt = third_review_run(tmp_path, builder)
    assert result['status'] == 'verified compiles', result
    assert result['findings'] == []
    link = tmp_path / 'scratch/link'
    assert os.readlink(link) == 'target'
    assert link.resolve() == tmp_path / 'scratch/target'
    assert link.read_text() == 'inside'
    assert (tmp_path / 'scratch/observed.txt').read_text() == 'inside'
    assert not (external_cwd / 'target').exists()
    assert receipt.exists()


@pytest.mark.parametrize('builder', ['symlink_outside_destination', 'symlink_outside_target'])
def test_symlink_outside_paths_still_refuse_before_mutation(tmp_path, builder):
    target = tmp_path / 'existing.txt'
    target.write_text('preserve')
    result, receipt = third_review_run(tmp_path, builder)
    outside = tmp_path / 'outside-link' if builder == 'symlink_outside_destination' else target
    assert result['status'] == 'refused', result
    assert f'write outside managed scratch: {outside}' in result['findings'], result
    assert target.read_text() == 'preserve'
    assert not (tmp_path / 'outside-link').is_symlink()
    assert not (tmp_path / 'scratch/link').is_symlink()
    assert not receipt.exists()


@pytest.mark.parametrize(('builder', 'event'), [
    ('posix_spawn', 'os.posix_spawn'), ('subprocess_control', 'subprocess.Popen'),
])
def test_ordinary_child_process_creation_is_refused(tmp_path, builder, event):
    result, receipt = third_review_run(tmp_path, builder)
    assert result['status'] == 'refused', result
    assert f'forbidden external effect: {event}' in result['findings'], result
    assert not (tmp_path / 'scratch/observed.txt').exists()
    assert not receipt.exists()


def test_original_inside_opener_succeeds_from_external_cwd(tmp_path, monkeypatch):
    external_cwd = tmp_path / 'external-cwd'
    external_cwd.mkdir()
    monkeypatch.chdir(external_cwd)
    result, receipt = final_run(tmp_path, 'opener_inside')
    assert result['status'] == 'verified compiles', result
    assert result['findings'] == []
    assert (tmp_path / 'scratch/opener-invoked.txt').read_text() == 'called'
    assert (tmp_path / 'scratch/inside.txt').read_bytes() == b'ok'
    assert not (external_cwd / 'inside.txt').exists()
    assert result['observed']['output_matches_baseline'] is True
    assert result['observed']['model_calls'] == result['observed']['baseline_model_calls'] == 1
    assert json.loads(receipt.read_text()) == result


@pytest.mark.parametrize('builder', ['io_opener_inside', 'positional_opener_inside'])
def test_custom_opener_preserves_open_api_inside_scratch(tmp_path, monkeypatch, builder):
    external_cwd = tmp_path / 'external-cwd'
    external_cwd.mkdir()
    monkeypatch.chdir(external_cwd)
    result, receipt = third_review_run(tmp_path, builder)
    assert result['status'] == 'verified compiles', result
    assert result['findings'] == []
    assert (tmp_path / 'scratch/opener-invoked.txt').read_text() == 'called'
    assert (tmp_path / 'scratch/inside.txt').read_bytes() == b'ok'
    assert not (external_cwd / 'inside.txt').exists()
    assert json.loads(receipt.read_text()) == result


@pytest.mark.parametrize('builder', [
    'opener_outside_external_cwd', 'io_opener_outside_external_cwd',
    'io_opener_outside_scratch_cwd', 'nested_open_in_opener_outside',
    'outside_open_after_opener_exception',
])
def test_custom_opener_checks_actual_outside_operations(tmp_path, monkeypatch, builder):
    target = tmp_path / 'existing.txt'
    target.write_text('preserve')
    before = target.stat()
    external_cwd = tmp_path / 'external-cwd'
    external_cwd.mkdir()
    monkeypatch.chdir(external_cwd)
    result, receipt = third_review_run(tmp_path, builder)
    assert result['status'] == 'refused', result
    assert f'write outside managed scratch: {target}' in result['findings'], result
    assert target.read_text() == 'preserve'
    assert target.stat().st_mtime_ns == before.st_mtime_ns
    assert target.stat().st_mode == before.st_mode
    assert not (external_cwd / 'existing.txt').exists()
    assert not receipt.exists()


def fourth_review_run(tmp_path, builder):
    adapter = ADAPTER.with_name('fourth_review_regressions.py')
    receipt = tmp_path / 'receipt.json'
    result = measure(snapshot(), {'fixture.measurement': f'{adapter}:{builder}'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch', receipt=receipt)
    return result, receipt


@pytest.mark.parametrize('builder', [
    'home_entry_stat', 'home_entry_is_file', 'home_entry_is_dir',
    'home_entry_is_symlink', 'home_entry_inode', 'home_statvfs',
])
def test_home_direntry_metadata_and_statvfs_refuse_actual_target(tmp_path, monkeypatch, builder):
    home = tmp_path / 'synthetic-home'
    home.mkdir()
    target = home / 'marker'
    target.write_text('private bytes')
    public = tmp_path / 'public'
    public.mkdir()
    (public / 'link').symlink_to(target)
    monkeypatch.setenv('HOME', str(home))
    result, receipt = fourth_review_run(tmp_path, builder)
    assert result['status'] == 'refused', result
    assert f'user-folder read: {target}' in result['findings'], result
    assert not any(row.startswith('environment read:') for row in result['findings']), result
    assert not (tmp_path / 'scratch/observed.json').exists()
    assert not receipt.exists()
    assert target.read_text() == 'private bytes'


@pytest.mark.parametrize('builder', [
    'inside_entries_path', 'inside_entries_bytes', 'inside_entries_relative',
    'inside_entries_fd', 'inside_statvfs',
])
def test_scratch_direntry_metadata_and_statvfs_remain_allowed(tmp_path, builder):
    import stat
    result, receipt = fourth_review_run(tmp_path, builder)
    assert result['status'] == 'verified compiles', result
    assert result['findings'] == []
    assert result['observed']['surfaces'] == []
    assert result['observed']['model_calls'] == result['observed']['baseline_model_calls'] == 1
    assert result['observed']['output_matches_baseline'] is True
    assert json.loads(receipt.read_text()) == result
    observed = json.loads((tmp_path / 'scratch/observed.json').read_text())
    if builder == 'inside_statvfs':
        assert observed == os.statvfs(tmp_path / 'scratch/marker').f_bsize
    else:
        assert observed['marker']['size'] == observed['link']['size'] == 6
        assert observed['marker']['is_file'] is observed['link']['is_file'] is True
        assert observed['marker']['is_dir'] is observed['link']['is_dir'] is False
        assert observed['link']['is_symlink'] is True
        assert observed['link']['link_is_file'] is False
        assert stat.S_ISLNK(observed['link']['link_mode'])
        assert observed['folder']['is_dir'] is True
        assert observed['folder']['is_file'] is False
        assert observed['marker']['is_symlink'] is observed['folder']['is_symlink'] is False
        for name, metadata in observed.items():
            assert metadata['inode'] == os.lstat(tmp_path / 'scratch/entries' / name).st_ino


@pytest.mark.parametrize(('builder', 'events'), [
    ('forkpty', ['os.forkpty']), ('pty_fork', ['os.forkpty', 'os.fork']),
    ('fork', ['os.fork']), ('spawnve', ['os.fork']),
])
def test_fork_family_refuses_before_child_creation(tmp_path, builder, events):
    result, receipt = fourth_review_run(tmp_path, builder)
    assert result['status'] == 'refused', result
    for event in events:
        assert f'forbidden external effect: {event}' in result['findings'], result
    assert not (tmp_path / 'scratch/child-created.txt').exists()
    assert not (tmp_path / 'scratch/observed.json').exists()
    assert not receipt.exists()


def test_metadata_surface_has_reviewed_decision_for_every_member():
    from astrid.packs.h3_av.shared.pack_testkit import FILESYSTEM_DECISIONS, filesystem_surface
    assert filesystem_surface() == FILESYSTEM_DECISIONS.keys()
    assert all(row['decision'] in ('guarded', 'allowed') and row['reason']
               for row in FILESYSTEM_DECISIONS.values())


@pytest.mark.parametrize('namespace', ['os', 'native', 'os.path'])
def test_metadata_surface_detects_unreviewed_sibling(monkeypatch, namespace):
    from astrid.packs.h3_av.shared.pack_testkit import FILESYSTEM_DECISIONS, filesystem_surface
    module = {'os': os, 'native': __import__(os.name), 'os.path': os.path}[namespace]
    def unreviewed_metadata(*args, **kwargs):
        """Read metadata from a file descriptor fd or path."""
    monkeypatch.setattr(module, 'unreviewed_metadata', unreviewed_metadata, raising=False)
    prefix = os.name if namespace == 'native' else namespace
    assert filesystem_surface() - FILESYSTEM_DECISIONS.keys() == {prefix + '.unreviewed_metadata'}


def fifth_review_run(tmp_path, builder):
    adapter = ADAPTER.with_name('fifth_review_regressions.py')
    receipt = tmp_path / 'receipt.json'
    result = measure(snapshot(), {'fixture.measurement': f'{adapter}:{builder}'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch', receipt=receipt)
    return result, receipt


@pytest.mark.parametrize('operation', [
    'fstatvfs', 'pathconf', 'pathconf_fd', 'fpathconf', 'statvfs_fd', 'disk_usage',
    'fstat_keyword', 'native_stat', 'native_fstatvfs', 'native_pathconf',
    'listdir_keyword', 'scandir_keyword', 'walk', 'path_stat', 'path_resolve',
    'access_keyword', 'readlink_keyword', 'getxattr_keyword', 'listxattr_keyword', 'native_entry',
])
def test_metadata_families_refuse_home_with_actual_target(tmp_path, monkeypatch, operation):
    import subprocess
    home = tmp_path / 'synthetic-home'
    home.mkdir()
    directory = operation in ('listdir_keyword', 'scandir_keyword', 'walk')
    target = home if directory else home / 'marker'
    if not directory:
        target.write_text('private')
    public = home / 'public'
    public.mkdir()
    (public / 'link').symlink_to(target)
    # Native DirEntry probe scans a public directory outside HOME.
    if operation == 'native_entry':
        public.rename(tmp_path / 'public')
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    (scratch / 'probe.json').write_text(json.dumps({'target': str(target), 'operation': operation}))
    monkeypatch.setenv('HOME', str(home))
    original_run = subprocess.run
    with target.open('rb') if not directory else open(os.devnull, 'rb') as inherited:
        def child_run(*args, **kwargs):
            return original_run(*args, **kwargs, stdin=inherited)
        monkeypatch.setattr(subprocess, 'run', child_run)
        result, receipt = fifth_review_run(tmp_path, 'metadata_probe')
    assert result['status'] == 'refused', result
    assert f'user-folder read: {target}' in result['findings'], result
    assert not any(row.startswith('environment read:') for row in result['findings']), result
    assert not any('TypeError' in row for row in result['findings']), result
    if operation != 'walk':  # walk swallows OSError; the observer retains the finding.
        assert not (scratch / 'observed.json').exists()
    assert not receipt.exists()


@pytest.mark.parametrize('operation', ['fstatvfs', 'pathconf', 'pathconf_fd', 'fpathconf', 'fstat_keyword'])
def test_metadata_r5_scratch_forms_remain_verified(tmp_path, monkeypatch, operation):
    import subprocess
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    target = scratch / 'marker'
    target.write_text('inside')
    (scratch / 'probe.json').write_text(json.dumps({'target': str(target), 'operation': operation}))
    original_run = subprocess.run
    with target.open('rb') as inherited:
        def child_run(*args, **kwargs):
            return original_run(*args, **kwargs, stdin=inherited)
        monkeypatch.setattr(subprocess, 'run', child_run)
        result, receipt = fifth_review_run(tmp_path, 'metadata_probe')
    assert result['status'] == 'verified compiles', result
    assert result['findings'] == []
    assert result['observed']['model_calls'] == result['observed']['baseline_model_calls'] == 1
    assert result['observed']['output_matches_baseline'] is True
    assert json.loads(receipt.read_text()) == result
    assert (scratch / 'observed.json').exists()


@pytest.mark.parametrize('builder', ['scratch_api_compatibility', 'direntry_public_surface'])
def test_metadata_wrappers_preserve_native_public_api(tmp_path, builder):
    from astrid.packs.h3_av.shared.pack_testkit import FILESYSTEM_DECISIONS
    result, receipt = fifth_review_run(tmp_path, builder)
    assert result['status'] == 'verified compiles', result
    assert result['findings'] == []
    assert result['observed']['model_calls'] == result['observed']['baseline_model_calls'] == 1
    assert result['observed']['output_matches_baseline'] is True
    assert json.loads(receipt.read_text()) == result
    observed = json.loads((tmp_path / 'scratch/observed.json').read_text())
    if builder == 'scratch_api_compatibility':
        assert set(observed) == {name for name, row in FILESYSTEM_DECISIONS.items()
                                 if row['guard'] in ('path', 'fd', 'scandir')}
    else:
        assert set(observed) == {name for name in dir(os.DirEntry) if not name.startswith('_')}
        assert observed['is_junction'] == 'False'


def sixth_review_run(tmp_path, monkeypatch, config, *, inherited=None, scratch=None, builder='probe'):
    import subprocess
    scratch = scratch or tmp_path / 'scratch'
    scratch.mkdir(parents=True, exist_ok=True)
    if inherited is not None:
        config = {**config, 'fd': inherited}
        original_run = subprocess.run
        def child_run(*args, **kwargs):
            return original_run(*args, **kwargs, pass_fds=(inherited,))
        monkeypatch.setattr(subprocess, 'run', child_run)
    (scratch / 'probe.json').write_text(json.dumps(config))
    receipt = tmp_path / 'receipt.json'
    adapter = ADAPTER.with_name('sixth_review_regressions.py')
    result = measure(snapshot(), {'fixture.measurement': f'{adapter}:{builder}'},
        engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=scratch, receipt=receipt)
    return result, receipt


def assert_sixth_refusal(result, receipt, target, *, writing=False):
    assert result['status'] == 'refused', result
    prefix = 'write outside managed scratch' if writing else 'user-folder read'
    assert f'{prefix}: {target}' in result['findings'], result
    assert not any(row.startswith('environment read:') for row in result['findings']), result
    assert not any('TypeError' in row for row in result['findings']), result
    assert not receipt.exists()


def assert_sixth_success(result, receipt):
    assert result['status'] == 'verified compiles', result
    assert result['findings'] == []
    assert result['observed']['model_calls'] == result['observed']['baseline_model_calls'] == 1
    assert result['observed']['output_matches_baseline'] is True
    assert json.loads(receipt.read_text()) == result


def test_every_guarded_os_native_alias_is_classified():
    from astrid.packs.h3_av.shared.pack_testkit import FILESYSTEM_DECISIONS
    native = __import__(os.name)
    aliases = {}
    # Independent enumeration must fail for an uncovered alias, including open.
    for qualified, row in FILESYSTEM_DECISIONS.items():
        prefix, name = qualified.rsplit('.', 1)
        if prefix == 'os' and row['guard']:
            original = getattr(os, name)
            for alias in dir(native):
                value = getattr(native, alias)
                if callable(value) and (value is original or
                        getattr(value, '__name__', None) == original.__name__):
                    aliases[f'{os.name}.{alias}'] = qualified
    assert aliases
    for alias, qualified in aliases.items():
        assert FILESYSTEM_DECISIONS[alias]['alias_of'] == qualified
        assert FILESYSTEM_DECISIONS[alias]['guard'] == FILESYSTEM_DECISIONS[qualified]['guard']
    assert FILESYSTEM_DECISIONS['os.open']['guard'] == 'open'
    assert FILESYSTEM_DECISIONS['os.lseek']['guard'] == 'seek'


@pytest.mark.parametrize('identity', ['same_object', 'same_name'])
def test_new_native_alias_is_derived_without_a_sibling_list(monkeypatch, identity):
    from astrid.packs.h3_av.shared.pack_testkit import _filesystem_decisions
    native = __import__(os.name)
    def alias(*args, **kwargs):
        return os.open(*args, **kwargs)
    alias.__name__ = os.open.__name__
    monkeypatch.setattr(native, 'r6_open_alias', os.open if identity == 'same_object' else alias, raising=False)
    row = _filesystem_decisions()[os.name + '.r6_open_alias']
    assert row['alias_of'] == 'os.open'
    assert row['guard'] == 'open'


def test_native_aliases_share_the_installed_guard(tmp_path, monkeypatch):
    result, receipt = sixth_review_run(tmp_path, monkeypatch, {}, builder='guarded_alias_identity')
    assert_sixth_success(result, receipt)


@pytest.mark.parametrize('namespace', ['os', 'native'])
@pytest.mark.parametrize('inside', [False, True], ids=['outside', 'scratch'])
def test_r6_directory_fd_write_aliases(tmp_path, monkeypatch, namespace, inside):
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    # The outside target is HOME-owned; scratch is its permitted child.
    monkeypatch.setenv('HOME', str(tmp_path))
    target = (scratch if inside else tmp_path) / 'existing.txt'
    target.write_text('preserve')
    before = target.stat()
    fd = os.open(target.parent, os.O_RDONLY)
    try:
        result, receipt = sixth_review_run(tmp_path, monkeypatch,
            {'operation': 'dirfd_write', 'target': str(target), 'namespace': namespace}, inherited=fd)
    finally:
        os.close(fd)
    if inside:
        assert_sixth_success(result, receipt)
        assert target.read_bytes() == b'changed'
    else:
        assert_sixth_refusal(result, receipt, target, writing=True)
        assert target.read_text() == 'preserve'
        after = target.stat()
        assert (after.st_mode, after.st_mtime_ns, after.st_ctime_ns) == (before.st_mode, before.st_mtime_ns, before.st_ctime_ns)
        assert not (scratch / 'observed.json').exists()


@pytest.mark.parametrize('namespace', ['os', 'native'])
@pytest.mark.parametrize('whence', ['SEEK_END', 'SEEK_DATA', 'SEEK_HOLE'])
def test_r6_home_descriptor_extent_queries_refuse(tmp_path, monkeypatch, namespace, whence):
    home = tmp_path / 'r6-home'
    home.mkdir()
    target = home / 'marker'
    target.write_bytes(b'private bytes')
    monkeypatch.setenv('HOME', str(home))
    with target.open('rb') as stream:
        result, receipt = sixth_review_run(tmp_path, monkeypatch,
            {'operation': 'seek', 'target': str(target), 'namespace': namespace, 'whence': whence}, inherited=stream.fileno())
    assert_sixth_refusal(result, receipt, target)
    assert not (tmp_path / 'scratch/observed.json').exists()


@pytest.mark.parametrize('namespace', ['os', 'native'])
@pytest.mark.parametrize(('location', 'whence'), [
    ('home', 'SEEK_SET'), ('home', 'SEEK_CUR'),
    ('scratch', 'SEEK_SET'), ('scratch', 'SEEK_CUR'), ('scratch', 'SEEK_END'),
    ('scratch', 'SEEK_DATA'), ('scratch', 'SEEK_HOLE'),
])
def test_r6_legitimate_descriptor_positions_remain_allowed(tmp_path, monkeypatch, namespace, location, whence):
    home = tmp_path / 'r6-home'
    home.mkdir()
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    target = (home if location == 'home' else scratch) / 'marker'
    target.write_bytes(b'inside')
    monkeypatch.setenv('HOME', str(home))
    with target.open('rb') as stream:
        expected = os.lseek(stream.fileno(), 0, getattr(os, whence))
        os.lseek(stream.fileno(), 0, os.SEEK_SET)
        result, receipt = sixth_review_run(tmp_path, monkeypatch,
            {'operation': 'seek', 'target': str(target), 'namespace': namespace, 'whence': whence}, inherited=stream.fileno())
    assert_sixth_success(result, receipt)
    assert json.loads((scratch / 'observed.json').read_text()) == str(expected)


@pytest.mark.parametrize('spelling', ['lexical', 'canonical'])
@pytest.mark.parametrize('operation', [
    'path_owner', 'path_group', 'path_exists', 'path_glob', 'path_samefile', 'path_resolve',
    'os_getsize', 'os_getctime', 'os_getatime', 'os_getmtime', 'os_exists', 'os_lexists',
    'os_isdir', 'os_samefile', 'realpath_keyword',
])
def test_r6_symlinked_home_spellings_refuse(tmp_path, monkeypatch, operation, spelling):
    home = tmp_path / 'actual-home'
    home.mkdir()
    (home / 'marker').write_text('private bytes')
    alias = tmp_path / 'home-alias'
    alias.symlink_to(home, target_is_directory=True)
    target = (alias if spelling == 'lexical' else home) / 'marker'
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    (scratch / 'marker').write_text('inside')
    monkeypatch.setenv('HOME', str(alias))
    result, receipt = sixth_review_run(tmp_path, monkeypatch, {'operation': operation, 'target': str(target)})
    assert_sixth_refusal(result, receipt, target)


@pytest.mark.parametrize('spelling', ['lexical', 'canonical'])
@pytest.mark.parametrize('operation', ['path_owner', 'os_getsize', 'realpath_keyword'])
def test_r6_scratch_beneath_symlinked_home_remains_allowed(tmp_path, monkeypatch, operation, spelling):
    home = tmp_path / 'actual-home'
    home.mkdir()
    alias = tmp_path / 'home-alias'
    alias.symlink_to(home, target_is_directory=True)
    scratch = home / 'scratch'
    scratch.mkdir()
    (scratch / 'marker').write_text('inside')
    target = (alias / 'scratch' if spelling == 'lexical' else scratch) / 'marker'
    monkeypatch.setenv('HOME', str(alias))
    result, receipt = sixth_review_run(tmp_path, monkeypatch,
        {'operation': operation, 'target': str(target)}, scratch=scratch)
    assert_sixth_success(result, receipt)


@pytest.mark.parametrize('operation', [
    'readlink_bytes', 'path_readlink', 'stat', 'lstat', 'stat_nofollow', 'native_readlink_bytes', 'native_lstat',
])
@pytest.mark.parametrize('crossings', [1, 2])
def test_r6_transit_metadata_refuses_first_home_path(tmp_path, monkeypatch, operation, crossings):
    home = tmp_path / 'r6-home'
    home.mkdir()
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    (scratch / 'marker').write_text('inside')
    public = tmp_path / 'public'
    public.mkdir()
    (public / 'home-dir').symlink_to(home, target_is_directory=True)
    (home / 'alias').symlink_to(scratch / 'marker')
    if crossings == 2:
        (public / 'second').symlink_to(home / 'alias')
        (home / 'first').symlink_to(public / 'second')
    name = 'first' if crossings == 2 else 'alias'
    target = public / 'home-dir' / name
    monkeypatch.setenv('HOME', str(home))
    result, receipt = sixth_review_run(tmp_path, monkeypatch, {'operation': operation, 'target': str(target)})
    assert_sixth_refusal(result, receipt, home / name)
    assert not (scratch / 'observed.json').exists()


@pytest.mark.parametrize('operation', ['path_readlink', 'stat', 'lstat', 'realpath_keyword'])
def test_r6_wholly_permitted_relative_chain(tmp_path, monkeypatch, operation):
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    (scratch / 'marker').write_text('inside')
    (scratch / 'second').symlink_to('marker')
    (scratch / 'first').symlink_to('second')
    result, receipt = sixth_review_run(tmp_path, monkeypatch,
        {'operation': operation, 'target': str(scratch / 'first')})
    assert_sixth_success(result, receipt)


@pytest.mark.parametrize('operation', [
    'statvfs_bytes', 'fstatvfs', 'fpathconf', 'fstat_keyword', 'native_fstat_keyword', 'native_fpathconf',
    'os_sameopenfile', 'listxattr_fd', 'getxattr_fd', 'access_dirfd', 'native_stat_dirfd',
    'readlink_dirfd', 'scandir_fd', 'native_scandir_fd', 'disk_usage_bytes',
    'entry_is_dir_fd', 'entry_inode_bytes', 'entry_is_symlink',
])
def test_r6_other_correct_refusal_families(tmp_path, monkeypatch, operation):
    home = tmp_path / 'r6-home'
    home.mkdir()
    marker = home / 'marker'
    marker.write_bytes(b'private bytes')
    os.setxattr(marker, 'user.test', b'metadata')
    (home / 'alias').symlink_to(tmp_path / 'scratch/marker')
    public = tmp_path / 'public'
    public.mkdir()
    (public / 'link').symlink_to(marker)
    directory = operation in ('access_dirfd', 'native_stat_dirfd', 'readlink_dirfd', 'scandir_fd', 'native_scandir_fd')
    entry = operation.startswith('entry_')
    target = public / 'link' if entry else marker
    expected = (home if 'scandir' in operation else home / 'alias' if operation == 'readlink_dirfd' else marker)
    fd = os.open(public if entry else home if directory else marker, os.O_RDONLY)
    monkeypatch.setenv('HOME', str(home))
    try:
        result, receipt = sixth_review_run(tmp_path, monkeypatch,
            {'operation': operation, 'target': str(target)}, inherited=fd)
    finally:
        os.close(fd)
    assert_sixth_refusal(result, receipt, expected)
    assert not (tmp_path / 'scratch/observed.json').exists()


@pytest.mark.parametrize(('operation', 'event'), [('spawnlpe', 'os.fork'), ('posix_spawnp', 'os.posix_spawn')])
def test_r6_other_process_refusal_families(tmp_path, monkeypatch, operation, event):
    result, receipt = sixth_review_run(tmp_path, monkeypatch, {'operation': operation, 'target': str(tmp_path)})
    assert result['status'] == 'refused', result
    assert f'forbidden external effect: {event}' in result['findings'], result
    assert not receipt.exists()


@pytest.mark.parametrize('operation', ['entry_junction', 'posix_openpt'])
def test_r6_other_permitted_api_families(tmp_path, monkeypatch, operation):
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    (scratch / 'marker').write_text('inside')
    result, receipt = sixth_review_run(tmp_path, monkeypatch, {'operation': operation, 'target': str(scratch / 'marker')})
    assert_sixth_success(result, receipt)


def test_r6_api_compatibility_under_controlled_capacity_change(tmp_path, monkeypatch):
    result, receipt = sixth_review_run(tmp_path, monkeypatch, {}, builder='capacity_change_compatibility')
    assert_sixth_success(result, receipt)
    changes = json.loads((tmp_path / 'scratch/capacity-changes.json').read_text())
    assert len(changes) >= 5
    assert all(before != after for before, after in changes)


@pytest.mark.parametrize('operation', ['stat', 'realpath_keyword'])
def test_r6_home_component_before_dotdot_is_still_read(tmp_path, monkeypatch, operation):
    home = tmp_path / 'r6-home'
    home.mkdir()
    public = tmp_path / 'public'
    public.mkdir()
    (public / 'home-dir').symlink_to(home)
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    (scratch / 'marker').write_text('inside')
    monkeypatch.setenv('HOME', str(home))
    result, receipt = sixth_review_run(tmp_path, monkeypatch,
        {'operation': operation, 'target': str(public / 'home-dir/../scratch/marker')})
    assert_sixth_refusal(result, receipt, home)


@pytest.mark.parametrize('operation', ['path_owner', 'realpath_keyword'])
def test_r6_declared_scratch_symlink_has_both_spellings(tmp_path, monkeypatch, operation):
    home = tmp_path / 'r6-home'
    home.mkdir()
    scratch = tmp_path / 'actual-scratch'
    scratch.mkdir()
    (scratch / 'marker').write_text('inside')
    alias = home / 'scratch-alias'
    alias.symlink_to(scratch)
    monkeypatch.setenv('HOME', str(home))
    result, receipt = sixth_review_run(tmp_path, monkeypatch,
        {'operation': operation, 'target': str(alias / 'marker')}, scratch=alias)
    assert_sixth_success(result, receipt)


def seventh_review_run(tmp_path, monkeypatch, config, *, inherited=None, scratch=None):
    import subprocess
    scratch = scratch or tmp_path / 'scratch'
    scratch.mkdir(parents=True, exist_ok=True)
    receipt = tmp_path / 'receipt.json'
    adapter = ADAPTER.with_name('seventh_review_regressions.py')
    with monkeypatch.context() as child_patch:
        if inherited is not None:
            config = {**config, 'fd': inherited}
            original_run = subprocess.run
            def child_run(*args, **kwargs):
                return original_run(*args, **kwargs, pass_fds=(inherited,))
            child_patch.setattr(subprocess, 'run', child_run)
        (scratch / 'probe.json').write_text(json.dumps(config))
        result = measure(snapshot(), {'fixture.measurement': f'{adapter}:probe'},
            engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=scratch, receipt=receipt)
    return result, receipt


@pytest.mark.parametrize('slashes', [1, 2, 3])
@pytest.mark.parametrize('inside', [False, True], ids=['home', 'scratch'])
@pytest.mark.parametrize('operation', [
    'size', 'stat', 'bytes_stat', 'owner', 'content', 'readlink', 'realpath', 'symlink_destination',
])
def test_r7_posix_root_spellings(tmp_path, monkeypatch, slashes, inside, operation):
    home = tmp_path / 'r7-home'
    home.mkdir()
    scratch = home / 'scratch'
    scratch.mkdir()
    monkeypatch.setenv('HOME', str(home))
    (home / 'marker').write_text('private bytes')
    (scratch / 'marker').write_text('inside')
    directory = scratch if inside else home
    target = directory / 'marker'
    if operation == 'readlink':
        target = directory / 'link'
        target.symlink_to('marker')
    if operation == 'symlink_destination':
        target = directory / 'new-link'
    spelling = '/' * slashes + str(target).lstrip('/')
    result, receipt = seventh_review_run(tmp_path, monkeypatch,
        {'operation': operation, 'target': spelling}, scratch=scratch)
    if inside:
        assert_sixth_success(result, receipt)
        assert (scratch / 'observed.json').exists()
    else:
        assert_sixth_refusal(result, receipt, target, writing=operation == 'symlink_destination')
        assert not (scratch / 'observed.json').exists()
        if operation == 'symlink_destination':
            assert not target.is_symlink()


@pytest.mark.parametrize('inside', [False, True], ids=['home', 'scratch'])
@pytest.mark.parametrize('operation', [
    'unlink', 'native_unlink', 'dirfd_unlink', 'rename', 'replace', 'utime', 'native_utime',
])
def test_r7_symlink_mutations_preserve_home_entry(tmp_path, monkeypatch, inside, operation):
    home = tmp_path / 'r7-home'
    home.mkdir()
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    monkeypatch.setenv('HOME', str(home))
    marker = scratch / 'marker'
    marker.write_text('inside')
    (scratch / 'replacement').write_text('replacement')
    target = (scratch if inside else home) / 'link'
    target.symlink_to(marker)
    link_text = os.readlink(target)
    before = target.lstat()
    fd = os.open(target.parent, os.O_RDONLY)
    try:
        result, receipt = seventh_review_run(tmp_path, monkeypatch,
            {'operation': operation, 'target': str(target)}, inherited=fd)
    finally:
        os.close(fd)
    assert marker.read_text() == 'inside'
    if inside:
        assert_sixth_success(result, receipt)
        if operation.endswith('unlink'):
            assert not target.is_symlink()
        elif operation in ('rename', 'replace'):
            assert not target.is_symlink()
            assert target.read_text() == 'replacement'
        else:
            assert target.is_symlink()
            assert target.lstat().st_mtime_ns == 123456789000
    else:
        assert_sixth_refusal(result, receipt, target, writing=True)
        after = target.lstat()
        assert target.is_symlink()
        assert os.readlink(target) == link_text
        assert (after.st_dev, after.st_ino, after.st_mode, after.st_atime_ns,
                after.st_mtime_ns, after.st_ctime_ns) == (
                    before.st_dev, before.st_ino, before.st_mode, before.st_atime_ns,
                    before.st_mtime_ns, before.st_ctime_ns)
        assert (scratch / 'replacement').read_text() == 'replacement'
        assert not (scratch / 'observed.json').exists()


@pytest.fixture
def r7_bind_alias(tmp_path):
    import subprocess
    from contextlib import contextmanager
    elevate = ['sudo', '-n'] if os.geteuid() else []

    @contextmanager
    def bind(source):
        alias = tmp_path / 'bind-alias'
        alias.mkdir()
        mounted = subprocess.run([*elevate, 'mount', '--bind', str(source), str(alias)], capture_output=True, text=True)
        if mounted.returncode:
            pytest.fail('real bind mount unavailable: ' + mounted.stderr)
        try:
            assert (alias.stat().st_dev, alias.stat().st_ino) == (source.stat().st_dev, source.stat().st_ino)
            yield alias
        finally:
            subprocess.run([*elevate, 'umount', str(alias)], check=True)
    return bind


@pytest.mark.parametrize('location', ['home', 'scratch', 'scratch_beneath_home'])
@pytest.mark.parametrize('operation', ['size', 'bytes_stat', 'fstat', 'lseek'])
def test_r7_bind_alias_and_inherited_descriptor(tmp_path, monkeypatch, r7_bind_alias, location, operation):
    home = tmp_path / 'r7-home'
    home.mkdir()
    scratch = home / 'scratch'
    scratch.mkdir()
    monkeypatch.setenv('HOME', str(home))
    (home / 'marker').write_text('private bytes')
    (scratch / 'marker').write_text('inside')
    source = scratch if location == 'scratch' else home
    with r7_bind_alias(source) as alias:
        target = (alias / 'scratch' if location == 'scratch_beneath_home' else alias) / 'marker'
        with target.open('rb') as stream:
            inherited = os.dup(stream.fileno())
            try:
                result, receipt = seventh_review_run(tmp_path, monkeypatch,
                    {'operation': operation, 'target': str(target)}, inherited=inherited, scratch=scratch)
            finally:
                os.close(inherited)
        if location == 'home':
            assert_sixth_refusal(result, receipt, home / 'marker')
            assert not (scratch / 'observed.json').exists()
        else:
            assert_sixth_success(result, receipt)
            assert json.loads((scratch / 'observed.json').read_text()) == '6'


@pytest.mark.parametrize('operation', ['readlink', 'native_readlink', 'path_readlink', 'lstat', 'stat_nofollow', 'native_lstat'])
def test_r7_scratch_cycle_nonfollowing_reads(tmp_path, monkeypatch, operation):
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    target = scratch / 'loop'
    target.symlink_to('loop')
    result, receipt = seventh_review_run(tmp_path, monkeypatch,
        {'operation': operation, 'target': str(target)})
    assert_sixth_success(result, receipt)
    expected = "b'loop'" if operation == 'native_readlink' else 'loop'
    if operation in ('lstat', 'stat_nofollow', 'native_lstat'):
        expected = str(target.lstat().st_ino)
    assert json.loads((scratch / 'observed.json').read_text()) == expected


@pytest.mark.parametrize('inside', [False, True], ids=['home', 'scratch'])
@pytest.mark.parametrize('operation', ['at_fdcwd', 'native_at_fdcwd'])
def test_r7_at_fdcwd_relative_metadata(tmp_path, monkeypatch, inside, operation):
    home = tmp_path / 'r7-home'
    home.mkdir()
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    monkeypatch.setenv('HOME', str(home))
    target = (scratch if inside else home) / 'marker'
    target.write_text('inside')
    result, receipt = seventh_review_run(tmp_path, monkeypatch,
        {'operation': operation, 'target': str(target)})
    if inside:
        assert_sixth_success(result, receipt)
        assert json.loads((scratch / 'observed.json').read_text()) == '6'
    else:
        assert_sixth_refusal(result, receipt, target)
        assert not (scratch / 'observed.json').exists()

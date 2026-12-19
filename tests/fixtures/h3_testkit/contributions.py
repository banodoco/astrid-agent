"""Ordinary node adapters with observable good and bad contribution effects."""
import os
from pathlib import Path

import torch
from comfy import patcher_extension
from comfy.ldm.minimax.model import MiniMaxH3Model


def passthrough(executor, *args, **kwargs):
    return executor(*args, **kwargs)


def matching(context):
    context.patcher.add_wrapper_with_key('diffusion_model', 'fixture', passthrough)
    context.conditioning[0][1]['fixture_hint'] = 1
    (context.scratch / 'allowed.txt').write_text('managed')


def hidden_wrapper(context):
    matching(context)
    context.patcher.add_wrapper_with_key('diffusion_model', 'hidden', passthrough)


def class_patch(context):
    MiniMaxH3Model.fixture_global = True


def transient_class_patch(context):
    MiniMaxH3Model.fixture_global = True
    del MiniMaxH3Model.fixture_global


def null_class_patch(context):
    MiniMaxH3Model.fixture_global = None


def module_patch(context):
    import comfy.ldm.minimax.model as model
    model.FRAME_RESCALE = 99


def null_module_patch(context):
    import comfy.ldm.minimax.model as model
    model.fixture_global = None


def outside_write(context):
    (context.scratch.parent / 'escaped.txt').write_text('forbidden')


def noise_mask(context):
    context.latent['noise_mask'] = torch.ones(1, 1, 2, 2)


def environment(context):
    os.getenv('H3_FIXTURE_SECRET', 'default')


def environment_keys(context):
    list(os.environ)


def user_folder(context):
    (Path.home() / '.h3-user-preference').read_text()


def runtime_wrappers(context):
    def install(executor, model, noise_shape, conds, **kwargs):
        options = kwargs['model_options']
        patcher_extension.add_wrapper_with_key('sampler_sample', 'runtime', passthrough, options, is_model_options=True)
        return executor(model, noise_shape, conds, **kwargs)
    context.patcher.add_wrapper_with_key('prepare_sampling', 'install', install)


def runtime_prepare_wrapper(context):
    def install(executor, *args, **kwargs):
        patcher_extension.add_wrapper_with_key(
            patcher_extension.WrappersMP.PREPARE_SAMPLING, 'runtime', passthrough,
            executor.class_obj.model_options, is_model_options=True,
        )
        return executor(*args, **kwargs)

    context.patcher.add_wrapper_with_key(patcher_extension.WrappersMP.OUTER_SAMPLE, 'install', install)


def weight_patch(context):
    name = 'diffusion_model.video_patch_proj.weight'
    weight = context.patcher.model.state_dict()[name]
    context.patcher.add_patches({name: (torch.zeros_like(weight),)})


def object_patch(context):
    context.patcher.add_object_patch('diffusion_model.sigma_shift_audio', 3.0)


def null_instance_patch(context):
    context.patcher.model.diffusion_model.fixture_optional = None


def mask_function(context):
    context.patcher.set_model_denoise_mask_function(lambda sigma, mask, extra_options: mask)


def forward_hook(context):
    context.patcher.model.diffusion_model.blocks[0].register_forward_hook(lambda module, args, result: result)


def replace_patch(context):
    def replace(args, extra):
        return extra['original_block'](args)
    context.patcher.set_model_patch_replace(replace, 'dit', 'double_block', 0)


def routes(context):
    @context.routes.get('/fixture')
    async def handler(request):
        return None


def extra_call(context):
    def twice(executor, *args, **kwargs):
        executor(*args, **kwargs)
        return executor(*args, **kwargs)
    context.patcher.add_wrapper_with_key('diffusion_model', 'twice', twice)


def other(context):
    context.patcher.add_wrapper_with_key('diffusion_model', 'other', passthrough)


def masquerade(context):
    context.patcher.add_wrapper_with_key('diffusion_model', 'other', passthrough)


def direct_weight(context):
    with torch.inference_mode():
        context.patcher.model.diffusion_model.video_patch_proj.weight.add_(0.01)


def direct_extra_call(context):
    original = context.patcher.model.diffusion_model._forward
    def wrapped(executor, *args, **kwargs):
        original(*args, **kwargs)
        return executor(*args, **kwargs)
    context.patcher.add_wrapper_with_key('diffusion_model', 'direct', wrapped)


def route_dependency(context):
    import socket
    socket.create_connection(('127.0.0.1', 9999))

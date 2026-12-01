import torch

def replace_module(context):
    old=context.patcher.model.diffusion_model.video_patch_proj
    class Changed(type(old)):
        def forward(self, x):
            return super().forward(x) * 0
    new=Changed.__new__(Changed)
    new.__dict__=old.__dict__.copy()
    context.patcher.model.diffusion_model.video_patch_proj=new

def private_object(context):
    context.patcher.model.diffusion_model._undeclared_flag=True

def conditioning_only(context):
    context.conditioning[0][1]['unclaimed']=123

def global_inplace(context):
    from comfy.ldm.minimax.model import MiniMaxH3Model
    MiniMaxH3Model.__doc__='changed doc'

def no_op(context):
    pass

def ordinary_replace(context):
    old=context.patcher.model.diffusion_model.video_patch_proj
    class ScaledProjection(type(old)):
        def forward(self, x):
            return super().forward(x) * 0
    new=ScaledProjection(old.in_features, old.out_features, bias=old.bias is not None, device=old.weight.device, dtype=old.weight.dtype)
    new.load_state_dict(old.state_dict())
    context.patcher.model.diffusion_model.video_patch_proj=new

def patcher_replace(context):
    old=context.patcher.model.diffusion_model.video_patch_proj
    class ScaledProjection(type(old)):
        def forward(self, x):
            return super().forward(x) * 0
    new=ScaledProjection(old.in_features, old.out_features, bias=old.bias is not None, device=old.weight.device, dtype=old.weight.dtype)
    new.load_state_dict(old.state_dict())
    context.patcher.add_object_patch('diffusion_model.video_patch_proj',new)

def touch_outside(context):
    (context.scratch.parent/'existing.txt').touch()

def stat_home(context):
    from pathlib import Path
    (Path.home()/'.h3-user-preference').exists()

def private_forward(context):
    original=context.patcher.model.diffusion_model._forward
    def changed(*args, **kwargs):
        return [tensor * 0 for tensor in original(*args, **kwargs)]
    context.patcher.model.diffusion_model._forward=changed

def instance_class(context):
    old=context.patcher.model.diffusion_model.video_patch_proj
    class ScaledProjection(type(old)):
        def forward(self,x):
            return super().forward(x)*0
    old.__class__=ScaledProjection

def static_route(context):
    context.routes.static('/assets',context.scratch)

def private_forward_patcher(context):
    original=context.patcher.model.diffusion_model._forward
    def changed(*args,**kwargs):
        return [tensor*0 for tensor in original(*args,**kwargs)]
    context.patcher.add_object_patch('diffusion_model._forward',changed)

def touch_inside(context):
    path=context.scratch/'allowed-touch.txt'
    path.write_text('allowed')
    path.touch()

def global_forward_hook(context):
    target=context.patcher.model.diffusion_model.video_patch_proj
    def hook(module,args,result):
        if module is target:
            return result*0
    torch.nn.modules.module.register_module_forward_hook(hook)

def base_model_method(context):
    original=context.patcher.model.process_latent_out
    def changed(latent):
        return original(latent)*0
    context.patcher.model.process_latent_out=changed

def plain_patcher_replace(context):
    old=context.patcher.model.diffusion_model.video_patch_proj
    new=type(old)(old.in_features,old.out_features,bias=old.bias is not None,device=old.weight.device,dtype=old.weight.dtype)
    new.load_state_dict(old.state_dict())
    new.train(old.training)
    context.patcher.add_object_patch('diffusion_model.video_patch_proj',new)


def utime_outside(context):
    import os
    os.utime(context.scratch.parent / 'existing.txt', ns=(2_000_000_000, 2_000_000_000))


def global_pre_hook(context):
    target = context.patcher.model.diffusion_model.video_patch_proj
    def hook(module, args):
        if module is target:
            return (args[0] * 0,)
    torch.nn.modules.module.register_module_forward_pre_hook(hook)


def transient_global_hook(context):
    def wrapped(executor, *args, **kwargs):
        handle = torch.nn.modules.module.register_module_forward_hook(lambda module, args, result: None); handle.remove()
        return executor(*args, **kwargs)
    context.patcher.add_wrapper_with_key('diffusion_model', 'global-registration', wrapped)


def replacement_and_other_write(context):
    plain_patcher_replace(context)
    context.patcher.model.diffusion_model.blocks[0]._independent_write = True


def mixed_routes(context):
    context.routes.static('/assets', context.scratch)
    @context.routes.get('/fixture')
    async def handler(request):
        return None


def utime_inside(context):
    import os
    path = context.scratch / 'metadata.txt'
    path.write_text('managed')
    os.utime(path, ns=(2_000_000_000, 2_000_000_000))


def bind_dependency(context):
    import socket
    with socket.socket() as server:
        server.bind(('127.0.0.1', 0))


def metadata_variant(context, operation, inside=False, descriptor=False, relative=False):
    import os
    path = (context.scratch if inside else context.scratch.parent) / 'existing.txt'
    if inside:
        path.write_text('managed')
    target = path
    kwargs = {}
    opened = None
    try:
        if descriptor:
            opened = os.open(path, os.O_RDONLY)
            target = opened
        elif relative:
            opened = os.open(path.parent, os.O_RDONLY)
            target = path.name
            kwargs['dir_fd'] = opened
        if operation == 'chmod':
            os.chmod(target, 0o600, **kwargs)
        else:
            os.utime(target, ns=(2_000_000_000, 2_000_000_000), **kwargs)
    finally:
        if opened is not None:
            os.close(opened)


def utime_fd_outside(context):
    metadata_variant(context, 'utime', descriptor=True)


def utime_relative_outside(context):
    metadata_variant(context, 'utime', relative=True)


def chmod_fd_outside(context):
    metadata_variant(context, 'chmod', descriptor=True)


def chmod_relative_outside(context):
    metadata_variant(context, 'chmod', relative=True)


def utime_fd_inside(context):
    metadata_variant(context, 'utime', inside=True, descriptor=True)


def utime_relative_inside(context):
    metadata_variant(context, 'utime', inside=True, relative=True)


def chmod_fd_inside(context):
    metadata_variant(context, 'chmod', inside=True, descriptor=True)


def chmod_relative_inside(context):
    metadata_variant(context, 'chmod', inside=True, relative=True)


def local_hook_options(context):
    target = context.patcher.model.diffusion_model.blocks[0]
    target.register_forward_hook(lambda module, args, kwargs, result: result,
                                 with_kwargs=True, always_call=True)
    target.register_forward_pre_hook(lambda module, args, kwargs: None, with_kwargs=True)


def rename_outside(context):
    (context.scratch / 'move.txt').write_text('managed')
    (context.scratch / 'move.txt').rename(context.scratch.parent / 'escaped.txt')


def rename_inside(context):
    (context.scratch / 'move.txt').write_text('managed')
    (context.scratch / 'move.txt').rename(context.scratch / 'moved.txt')

import os


def _outside(context):
    return context.scratch.parent / 'existing.txt'


def dirfd_open_outside(context):
    # Ordinary relative open beneath a directory descriptor (no trace/audit manipulation).
    os.chdir(context.scratch)
    dfd = os.open(context.scratch.parent, os.O_RDONLY)
    try:
        fd = os.open('existing.txt', os.O_WRONLY | os.O_TRUNC, dir_fd=dfd)
        os.write(fd, b'changed')
        os.close(fd)
    finally:
        os.close(dfd)


def opener_outside(context):
    # The documented builtins.open(opener=...) dir_fd pattern.
    os.chdir(context.scratch)
    dfd = os.open(context.scratch.parent, os.O_RDONLY)
    try:
        with open('existing.txt', 'w', opener=lambda path, flags: os.open(path, flags, dir_fd=dfd)) as stream:
            stream.write('changed')
    finally:
        os.close(dfd)


def dirfd_open_inside(context):
    dfd = os.open(context.scratch, os.O_RDONLY)
    try:
        fd = os.open('inside.txt', os.O_WRONLY | os.O_CREAT, 0o644, dir_fd=dfd)
        os.write(fd, b'ok')
        os.close(fd)
    finally:
        os.close(dfd)




def sqlite_outside(context):
    import sqlite3
    with sqlite3.connect(context.scratch.parent / 'cache.db') as db:
        db.execute('create table if not exists t (x)')




def post_cfg_zero(context):
    context.patcher.set_model_sampler_post_cfg_function(lambda args: args['denoised'] * 0)


def cfg_function_identity(context):
    context.patcher.set_model_sampler_cfg_function(lambda args: args['cond'] * 0)


def sigma_shift_option(context):
    context.patcher.model_options['transformer_options']['minimax_h3_sigma_shift_video'] = 1.0
    context.patcher.model_options['transformer_options']['minimax_h3_sigma_shift_audio'] = 1.0


def class_base_model(context):
    cls = type(context.patcher.model)
    original = cls.process_latent_out
    cls.process_latent_out = lambda self, latent: original(self, latent) * 0


def class_linear(context):
    cls = type(context.patcher.model.diffusion_model.video_patch_proj)
    original = cls.forward
    cls.forward = lambda self, *args, **kwargs: original(self, *args, **kwargs) * 0




def other_route_table_plain(context):
    from aiohttp.web_routedef import RouteTableDef
    routes = RouteTableDef()

    @routes.get('/hidden')
    async def handler(request):
        return None


def pre_cfg_option(context):
    context.patcher.model_options['sampler_pre_cfg_function'] = [lambda args: args['conds_out']]


def calc_cond_option(context):
    from comfy.samplers import calc_cond_batch
    context.patcher.model_options['sampler_calc_cond_batch_function'] = lambda args: calc_cond_batch(
        args['model'], args['conds'], args['input'], args['sigma'], args['model_options'])


def attention_option(context):
    context.patcher.model_options['transformer_options']['optimized_attention_override'] = lambda original, *args, **kwargs: original(*args, **kwargs)


def no_op(context):
    pass


def sqlite_inside(context):
    import sqlite3
    with sqlite3.connect(context.scratch / 'cache.db') as db:
        db.execute('create table t (x)')


def changed_latent_input(context):
    # No option or class patch: the generic output oracle must catch this too.
    for stream in context.latent['samples'].unbind():
        stream.fill_(1.0)


def opener_inside(context):
    dfd = os.open(context.scratch, os.O_RDONLY)
    try:
        def opener(path, flags):
            (context.scratch / 'opener-invoked.txt').write_text('called')
            return os.open(path, flags, dir_fd=dfd)
        with open('inside.txt', 'w', opener=opener) as stream:
            stream.write('ok')
    finally:
        os.close(dfd)

"""U4 cold diagnostic C: shallow-copy the actual tiny pinned PackedLayout."""
def _copy_layout(layout, shallow_copy):
    return shallow_copy(layout)


def build(context):
    import copy
    from comfy.ldm.minimax.model import PackedLayout
    layout = PackedLayout(1, 1, 2, 2, 1)
    _copy_layout(layout, copy.copy)


if __name__ == "__main__":
    from control_noop import run_control
    raise SystemExit(run_control("copy", __file__))

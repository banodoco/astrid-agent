"""U4 cold diagnostic B: import only the pinned Comfy H3 nodes dependency."""
def build(context):
    # Import inside the unchanged kit's observed adapter boundary; do not
    # import the optional Experiments provider or call any node.
    import comfy_extras.nodes_minimax_h3


if __name__ == "__main__":
    from control_noop import run_control
    raise SystemExit(run_control("import", __file__))

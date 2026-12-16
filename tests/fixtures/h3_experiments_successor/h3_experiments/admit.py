"""Pure admission rules; no node imports, network, file I/O or activation."""

MASK_REASON = "Mask Profile requires a MASK input shaped H×W or T×H×W and returns two complementary MASK outputs; the managed standalone action has no approved two-mask execution/output binding or cached node pin yet. No files are produced. https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/masks/mask_profile.py#L14-L63"
BLEND_REASON = "Omni Reference Blend requires two separate singleton conditioning values with compatible reference slots, not the single joined conditioning handle or a multi-entry conditioning value. The current post-join socket cannot supply both independent inputs. https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/conditioning/reference_blend.py#L16-L106"
HEAD_REASON = "Virtual Head Start requires a real frame-zero latent anchor for a nonzero offset; the current out_of_canvas_position clock has no explicit source/spatial mapping in H3. A FirstFrame branch label alone is not proof of that mapping. https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/timeline/virtual_head_start.py#L7-L38"
ZERO_REASON = "A zero forward_seconds disables the keyed wrapper; omit the contribution rather than claim a wrapper write. https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/timeline/timeline_offset.py#L9-L48"


def admit_mask_profile(facts):
    return MASK_REASON


def admit_omni_reference_blend(facts):
    return BLEND_REASON


def admit_virtual_head_start(facts):
    return HEAD_REASON


def admit_timeline_offset(facts):
    params = facts.get("parameters", {}).get("h3_experiments.timeline_offset", {})
    if params.get("forward_seconds", 5) == 0:
        return ZERO_REASON
    return None


def run_mask_profile():
    """An unavailable action must fail, not produce placeholder output."""
    raise ValueError(MASK_REASON)

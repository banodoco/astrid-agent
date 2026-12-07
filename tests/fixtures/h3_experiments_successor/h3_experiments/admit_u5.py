"""CS-12 U5: source-backed, fail-closed admission only. No imports, execution or I/O."""

MASKED_CONDITIONING_GUIDER_REASON = "Masked Conditioning Guider requires joint H3 AV latents, refuses area conditioning, and expects separate full-canvas mask-bearing entries for masked blending; embedding_overlap requires at least two entries and adds data-dependent pairwise model evaluations. No admitted CPU runtime schema and branch/cost witness establish those inputs and evaluations; refuse before claim. https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/sampling/masked_guider.py#L13-L98 https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/sampling/masked_guider.py#L101-L121"


def admit_masked_conditioning_guider(facts):
    return MASKED_CONDITIONING_GUIDER_REASON


REGIONAL_ATTENTION_GUIDER_REASON = "Regional Attention Guider requires the native MiniMaxH3Model, compatible batch-one I2V conditioning entries with per-source masks and no Omni references, area, hooks, control, gligen or percent gating. The cloned native attention and text-embedding patches have no admitted CPU runtime schema and footprint witness for this provider. Refuse before claim. https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/sampling/regional_attention.py#L18-L46 https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/sampling/regional_attention.py#L227-L239"


def admit_regional_attention_guider(facts):
    return REGIONAL_ATTENTION_GUIDER_REASON


REGIONAL_INTERACTION_GUIDER_REASON = "Regional Interaction Guider requires the native MiniMaxH3Model and the same compatible masked I2V conditioning as Regional Attention Guider, with interaction in [0,1]. Its cloned attention/text patches and sampling-scoped routing have no admitted CPU runtime schema and footprint witness. Refuse before claim. https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/sampling/regional_attention.py#L18-L46 https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/sampling/regional_interaction.py#L49-L63 https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/sampling/regional_interaction.py#L67-L94"


def admit_regional_interaction_guider(facts):
    return REGIONAL_INTERACTION_GUIDER_REASON


CONTINUATION_SAMPLER_REASON = "Continuation Sampler requires an admitted Regional Attention or Regional Interaction guider, a wrapped sampler, native joint AV latents, a schedule ending at zero and a verified cycles arrangement with length/time map and per-cycle seed receipt. Neither regional guider is admitted. Later cycles directly construct a joint noise_mask in carry_prefix, contrary to H3's sole-writer contract; https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/sampling/continuation.py#L182-L195. Upstream checkpoint saving defaults to true; no executable loop or explicit false checkpoint binding has been proved. Refuse before claim, with no checkpoint, resume or other file output. https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/sampling/continuation.py#L280-L320 https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/14cc4824d965f7c900b427b4d2d0241c8e7df58c/sampling/continuation.py#L330-L378"


def admit_continuation_sampler(facts):
    return CONTINUATION_SAMPLER_REASON

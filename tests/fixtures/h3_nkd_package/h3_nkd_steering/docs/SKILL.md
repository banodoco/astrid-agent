---
name: h3_nkd_steering
description: Prepare ordinary audio guides through the independently pinned NKD Event Curve node.
---

# H3 NKD steering

## Availability

Discover `h3_nkd_steering.media_curve` through the ordinary pack action inventory. Its absence does not prevent native H3 jobs. The companion provides no new H3 lever or socket lowering. The pinned external source and GPL-3.0 license are in [node-source.json](../node-source.json). Only an admitted ComfyUI worker with the exact source may run the graph; this pack does not install or activate it on discovery.

The action takes `mode` (P, F, M, B, U or W), `length` in seconds, optional `fps` (24 by default), `offset` and `strength`, and exactly one managed file input: `points` (JSON normalized [x,y] pairs with optional corner boolean), `from_audio` (loudness) or `from_video` (motion). Length must fit the frame grid. The upstream offset is in cycles and is ignored for custom or source-derived curves; it is not H3's denoising phase.

Invoke the action through the ordinary Runtime/SDK action path with a child-delegation policy admitting the exact `vibecomfy.run` capability digest on its selected CPU ComfyUI target and enough bounded derived-file capacity for the authored bundle and media archive. An existing admitted loopback CPU endpoint can be passed as `comfy_url`. No GPU model is loaded by the graph. The action settles `curve.wav` and `curve.provenance.json`; the former is a regular managed audio asset. The generic action route is used rather than adding an NKD-specific core CLI command.

Use the WAV at frame 0 as an ordinary `role: guide`, `modality: audio` item; choose a denoising `phase` on that H3 request, independently of curve offset. The cue can bias timing but does not guarantee words, onset or exactness. See [the example](templates/nkd-availability.md).

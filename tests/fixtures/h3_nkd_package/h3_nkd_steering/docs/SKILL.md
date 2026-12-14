---
name: h3_nkd_steering
description: Identify the independently pinned NKD steering provider and its availability for H3.
---

# H3 NKD steering

## Availability

This companion carries metadata for NKD Basic Tools, not an executable action. Its H3 provider point is version 1. H3 remains usable when this companion is absent or removed. No native H3 graph needs NKD merely because the companion is present.

The external ComfyUI node repository is [NKD Basic Tools](https://github.com/Nekodificador/ComfyUI-NKD-Basic-Tools/tree/c157722a2b484d80dee6b6d3f166c90d9ec197b8), at commit `c157722a2b484d80dee6b6d3f166c90d9ec197b8`, under GPL-3.0. See [the node declaration](../node-source.json) for the exact identity and object-info lookup. No upstream node code is included. This pack neither downloads nor activates the nodes; schema identity is not evidence that a worker has the nodes installed.

The Event Curve node makes a soft timing cue, not spoken words or a transcript. MiniMax Guides schedules conditioning during denoising; that clock differs from clip time. No curve tool or custom guide lowering is exposed by this release. Use ordinary H3 capabilities for supported jobs; do not request the future NKD action until it actually ships and is admitted. See [the availability example](templates/nkd-availability.md).

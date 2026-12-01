# F4 selected-model interface — first implementation slice

The actual CLI inspector and receipt-bound managed engine align now consume
`selected_model_actions`. F4's immutable target descriptor binds root, model
and node roots, interpreter, endpoint, model lock and installed receipt hash.
The canonical action binds effective URL (or explicit absent source), normalized
destination, size, SHA-256 and verification policy. Observation is separate.
The selected managed engine is given its own root by managed preparation;
it does not resolve the global default. The native worker still owns its
existing fetch command. Trust stays unverified and never calls this verifier.

No public manifest, flags, consent, pin or P90 digest changes. Actual CLI apply
and selected-engine model fetch reject a changed binding; the CLI still uses
its existing lock and code approval handling, and managed preparation still
runs native commands under custody. The new tests exercise the real ingress
and compare the selected action/observation before any fake effect.

**Incomplete F4:** the native command still invokes workflow-wide fetch and
does not consume exact selected actions. The CLI and native worker have not
yet been collapsed to one staged per-model writer. The manager must coordinate
the `managed_preparation._command/_native` transport, including exact worker
interpreter, selected receipt and capsule revalidation, existing native
diagnostics and quota behavior, and unbound legacy engine alignment. No host
fallback or second downloader is added by this slice. An absent model source
is not fetch authority. Receiptless descriptors are injected fixtures, not
installed-target admission evidence.

**WS-16 remains open:** the exact WS-9 public plan and WS-3 approved snapshot,
authority, restart journal and staged publication join, compatibility mapping
of old align bool/fetch digest, and actual single-writer proof. The previous
draft adapter remains unconnected. Do not treat this commit as F4 completion.

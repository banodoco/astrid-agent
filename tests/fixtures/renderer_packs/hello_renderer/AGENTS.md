# Hello renderer

This example belongs to Plan 128, CR-6. Its `hello-square` element uses the
pack's `hello_renderer.square` clip renderer. The renderer draws a moving
yellow square on a transparent full canvas with Pillow.

Read `astrid/packs/rendering/docs/references/add-a-renderer.md` in the Agent
source checkout for the contract, source installation and editor proof.
Install this directory as an ordinary source pack in a disposable development
checkout. Do not register it in a test registry or add it to application code.
The sibling proof harness owns its temporary Runtime and timeline; the pack
itself contains no fixture setup, host registration or Runtime calls.

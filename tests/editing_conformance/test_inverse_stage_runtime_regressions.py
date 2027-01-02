"""Authenticated Runtime proof for the five retained R2 inverse classes: retired (Plan 91 AG-A7i-A).

Every id this module held is retired under D5 (Plan 91 ``inputs.md``): with no users yet, only
current behaviour, and updating from the previous published release, is supported, and a test of
anything older -- older formats, tests that rebuild a historical commit's state -- is deleted,
citing the retiring change or that line.

The module pinned two historical commits and asserted the byte identity of the four files its
``_assert_source_identity`` read:

* Runtime commit ``6634a17f3ffd885567ba3c91b6c7a560df7375a4`` (``RUNTIME_COMMIT``), and
* agent commit ``a30e74e901a28b39c28facba3deb00d76f186e23`` (``AGENT_COMMIT``).

The pinned Runtime checkout (``runtime.lock.json`` ``source_commit``
``b9cf378a0bb19cfc27d50a97aa685a404372847e``, refreshed by ``1760ed812``) no longer contains
``6634a17f``, so ``tests/helpers/runtime.py::runtime_checkout`` fails the fixture before the
assertion is reached; and all four files it hashed have moved since the pin:

=========================================  ==================  =======================
file                                       pinned              pinned checkout
=========================================  ==================  =======================
runtime_protocol/timeline_commit_auth.py   4ac2b879...         40ffeb6a...
runtime_protocol/timeline_commit_store.py  2a68990b...         8f519895...
astrid/sdk/timeline/commit.py              2b81e46a...         a16fc72c...
astrid/sdk/timeline/inverse.py             6c794734...         9f7b3c44...
=========================================  ==================  =======================

so ``_assert_source_identity`` cannot pass at the current head even with ``6634a17f`` present.
The fixture's own baseline is refused by the pinned Runtime ("clips[0].text must be an object for
clipType 'text'"), i.e. its clip format predates the pin.

Retired ids, one row each, all pinned to Runtime ``6634a17f`` (unreachable from the pin above):

* ``test_known_inverse_refuses_forged_source_publication_and_step_without_writes`` -- D5; pinned
  Runtime ``6634a17f`` and agent ``a30e74e9`` bytes, neither reachable.
* ``test_known_inverse_refuses_native_write_and_aba_without_writes`` -- D5; same pin.
* ``test_known_whole_inverse_authenticates_forward_history_and_exact_redo[case-4-two-step-clips-before]``
  -- D5; same pin.
* ``test_known_whole_inverse_authenticates_forward_history_and_exact_redo[case-16-two-step-clips-after]``
  -- D5; same pin.
* ``test_known_whole_inverse_authenticates_forward_history_and_exact_redo[case-28-two-step-config-clips-before]``
  -- D5; same pin.
* ``test_known_whole_inverse_authenticates_forward_history_and_exact_redo[case-40-two-step-config-clips-after]``
  -- D5; same pin.
* ``test_known_whole_inverse_authenticates_forward_history_and_exact_redo[case-49-native-whole]``
  -- D5; same pin.

The current inverse path is covered by the passing
``tests/editing_conformance/test_authenticated_inverse_restoration.py`` (literal identities,
exact redo, intervening-write ABA guard) and the other ``tests/editing_conformance`` runtime
commit suites, which run against the vendored pin (``vendored_runtime_commit()``).
"""

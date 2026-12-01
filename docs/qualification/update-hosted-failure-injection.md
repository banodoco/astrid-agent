# Hosted update failure injection

The test-only worker fault uses `scripts/journey_update_fault.py` and its native connect interposer. A transient user-service drop-in loads the interposer in the update worker. It refuses the candidate health connection only while the linked transaction has switched to the candidate; the fault is inert when recovery begins. A bounded lease and explicit cleanup constrain its lifetime.

The receipt gate requires an accepted Update now operation, the associated job and transaction, observed switched and rollback phases, the native refusal witness, and a matching candidate verification traceback and installer outcome. It independently verifies the restored installation and confirms the fault was removed. Missing evidence fails the journey. Offline component tests do not establish that a particular hosted service manager loaded the interposer or that an installed transaction completed; use the hosted receipts for that claim.

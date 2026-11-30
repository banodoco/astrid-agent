# Installed update and rollback journey

Select `update_rollback_only` in `journey.yml`. The job runs the hosted-update driver on an isolated Linux service manager. It installs the served App's manifest, saves a three-media project, clicks Update now, saves while the candidate is live, forces the update worker's health check to fail, verifies the product transaction restored the admitted identity, reopens and edits the saved project, and clicks Update now again. Every stage and final cleanup must pass; the job and aggregate gate fail on missing evidence.

| Input | Meaning |
| --- | --- |
| `update_rollback_only` | Select this job; cannot be combined with another leg. |
| `served_release` | Positive integer in the served manifest and observed old Runtime identity. |
| `served_app_sha` | Full App commit independently captured from the served build; the built served App and exported manifest must match it. |
| `candidate` | JSON with full `app`, `agent`, `runtime`, `pinokio` SHAs, `manifest_sha256`, and an `artifacts` object containing SHA-256 digests for `public/install`, `public/install.sh`, and `public/install.ps1`. |
| `old_launcher_ref` | Full old launcher commit; validated as an input for shared journey provenance. The direct update leg does not launch Pinokio. |
| `stopped_path_agent_ref` | Full Agent commit for the stopped path; validated as an input for shared journey provenance. This leg does not exercise that separate stopped path. |

The served manifest supplies the old Agent and Runtime pins; the App build is independently checked against `served_app_sha`. Candidate manifest bytes, candidate pins, build identity and bootstrap artifact hashes are checked before installation. The worker-fault record, linked product job and journal, observed transaction phases, refusal witness and verification traceback jointly support the failure and rollback claim. The vendored projection tool invokes the selected App checkout's parser and loader and compares the same saved revision across the journey.

The older direct-installer rollback CLI remains available in `scripts/journey_update_rollback.py`, with its existing receipt checker and focused tests. It exercises a different historical behavior and is not the hosted Update now journey.

A green offline test run checks contracts and component behavior, not a hosted installation. Hosted results depend on the supplied tuple and runner; retain the uploaded receipts and logs, inspect the complete journey and final lifecycle gate, and do not infer success from partial stages.

#!/usr/bin/env bash
# Leave the test runner outside the root so real launches exercise admission.
set -euo pipefail
setup=$(command -v astrid-custody-setup)
sudo -n "$setup" --uid "$(id -u)"
exec "$@"

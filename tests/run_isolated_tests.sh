#!/usr/bin/env bash
# Runs the test suite with ONLY the isolated test-database credential
# in the environment -- never the admin/app passwords or the live
# database URL, so there is no route to film_completion_v2 in this
# process's environment at all, not just in the code path taken.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TEST_URL="$(grep '^FILM_COMPLETION_TEST_DATABASE_URL=' "$ROOT/.env" | cut -d= -f2-)"
cd "$ROOT"
env -i PATH="$PATH" HOME="$HOME" FILM_COMPLETION_TEST_DATABASE_URL="$TEST_URL" \
    python3 -m pytest "$@"

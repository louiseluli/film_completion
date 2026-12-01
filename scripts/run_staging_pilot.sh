#!/usr/bin/env bash
# Starts the pilot against an ISOLATED staging copy (never production) on 127.0.0.1:8400.
# Usage: scripts/run_staging_pilot.sh [film_completion_v2_decade2] [port]
set -euo pipefail
cd "$(dirname "$0")/.."
DB="${1:-film_completion_v2_decade2}"
PORT="${2:-8400}"
[[ "$DB" =~ ^film_completion_v2_decade[0-9]+$ ]] || { echo "refusing: $DB is not an isolated staging copy"; exit 1; }
set -a; . ./.env; set +a
FILM_COMPLETION_PG_DATABASE_URL="$(python3 - "$DB" <<'PY'
import os, sys
from urllib.parse import quote, urlparse
u = urlparse(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])
print(f"postgresql://film_completion_admin:{quote(os.environ['FILM_COMPLETION_PG_ADMIN_PASSWORD'], safe='')}@{u.hostname}:{u.port or 5432}/{sys.argv[1]}")
PY
)"
export FILM_COMPLETION_PG_DATABASE_URL
echo "staging pilot on http://127.0.0.1:${PORT}/ (database ${DB})"
exec .venv/bin/python -m uvicorn pilot.app:app --port "$PORT" --host 127.0.0.1

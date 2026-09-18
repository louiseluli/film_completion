#!/usr/bin/env bash
# Applies migrations/postgres/*.sql in numeric order, in one transaction
# per file, against $FILM_COMPLETION_PG_DATABASE_URL (or the DB name
# passed as $1). Requires FILM_COMPLETION_PG_ADMIN_PASSWORD in the
# environment (never printed, never logged).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DB="${1:-film_completion_v2}"

for f in "$DIR"/[0-9][0-9][0-9]_*.sql; do
    echo "applying: $(basename "$f")"
    PGPASSWORD="$FILM_COMPLETION_PG_ADMIN_PASSWORD" psql -U film_completion_admin -h localhost \
        -d "$DB" -v ON_ERROR_STOP=1 -f "$f"
done
echo "all migrations applied to $DB"

"""Safe diagnostic for film_completion_v2's Postgres env configuration.

Never run `cat .env | grep ...` or similar raw reads to check this
config -- a password embedded inside a DATABASE_URL (rather than under
its own PASSWORD= key) survives a grep/sed aimed only at PASSWORD=
lines and prints in full. This script parses the same env vars and
prints ONLY non-secret fields (role, host, port, dbname, whether a
password is set) -- the connection is never attempted here, so a
wrong-but-well-formed password still reports correctly without ever
proving or disproving connectivity by leaking anything.
"""
from __future__ import annotations

import os
import re

PG_ENV_VARS = [
    "FILM_COMPLETION_PG_DATABASE_URL",
    "FILM_COMPLETION_TEST_DATABASE_URL",
    "FILM_COMPLETION_PG_ADMIN_PASSWORD",
    "FILM_COMPLETION_PG_APP_PASSWORD",
]

_URL_RE = re.compile(r"^postgresql://(?P<user>[^:]+):(?P<password>[^@]+)@(?P<host>[^:/]+)(:(?P<port>\d+))?/(?P<dbname>[^?]+)$")


def describe_pg_env() -> dict:
    """One row per PG_ENV_VARS entry: whether it's set, and for a
    DATABASE_URL-shaped value, its non-secret parts (user/host/port/
    dbname) plus password_set -- never the password itself, never the
    raw value."""
    report = {}
    for key in PG_ENV_VARS:
        raw = os.environ.get(key)
        if raw is None:
            report[key] = {"set": False}
            continue
        m = _URL_RE.match(raw)
        if m:
            report[key] = {
                "set": True,
                "user": m.group("user"),
                "host": m.group("host"),
                "port": m.group("port") or "5432",
                "dbname": m.group("dbname"),
                "password_set": True,
            }
        else:
            # A bare password value (e.g. FILM_COMPLETION_PG_ADMIN_PASSWORD)
            report[key] = {"set": True, "password_set": True}
    return report


if __name__ == "__main__":
    import json

    print(json.dumps(describe_pg_env(), indent=2))

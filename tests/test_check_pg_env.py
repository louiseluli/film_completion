"""describe_pg_env must never surface a password value, whether it
arrives as its own bare env var or embedded inside a DATABASE_URL --
the exact shape that a grep/sed aimed only at PASSWORD= lines missed
and printed a live credential in full."""
from pipeline.postgres.check_pg_env import describe_pg_env


def test_database_url_password_never_appears_in_report(monkeypatch):
    monkeypatch.setenv("FILM_COMPLETION_PG_DATABASE_URL", "postgresql://film_completion_app:supersecret123@localhost:5432/film_completion_v2")
    report = describe_pg_env()
    entry = report["FILM_COMPLETION_PG_DATABASE_URL"]
    assert entry == {
        "set": True, "user": "film_completion_app", "host": "localhost",
        "port": "5432", "dbname": "film_completion_v2", "password_set": True,
    }
    assert "supersecret123" not in str(report)


def test_bare_password_var_never_echoed(monkeypatch):
    monkeypatch.setenv("FILM_COMPLETION_PG_ADMIN_PASSWORD", "anothersecret456")
    report = describe_pg_env()
    assert report["FILM_COMPLETION_PG_ADMIN_PASSWORD"] == {"set": True, "password_set": True}
    assert "anothersecret456" not in str(report)


def test_unset_var_reports_not_set(monkeypatch):
    monkeypatch.delenv("FILM_COMPLETION_TEST_DATABASE_URL", raising=False)
    report = describe_pg_env()
    assert report["FILM_COMPLETION_TEST_DATABASE_URL"] == {"set": False}

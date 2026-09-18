"""Tracked, tested PostgreSQL pipeline modules for film_completion_v2.

Replaces the one-off scripts originally prototyped under
scratchpad/watched_first/ -- every module here is importable, unit
tested, and safe to rerun. SQLite (data/film_completion.db) remains the
live application's source of truth throughout; these modules only ever
write to film_completion_v2, a shadow database with no application
traffic.
"""

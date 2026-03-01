"""
Thin re-export of Cinemorgue enrichment functions for server import.

The server imports from here to avoid executing the CLI
entrypoint in 07_cinemorgue.py on import.
"""

from importlib import import_module as _imp

_mod = _imp("07_cinemorgue")

ensure_schema = _mod.ensure_schema
enrich_title_deaths = _mod.enrich_title_deaths
enrich_person_deaths = _mod.enrich_person_deaths

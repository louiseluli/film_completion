"""
Thin re-export of enrichment functions for server import.

The server imports from here to avoid executing the CLI
entrypoint in 05_enrich.py on import.
"""

from importlib import import_module as _imp

_mod = _imp("05_enrich")

ensure_schema = _mod.ensure_schema
enrich_title = _mod.enrich_title
enrich_person = _mod.enrich_person
complete_person_filmography = _mod.complete_person_filmography

"""Fixed watched-film pair comparison between two feature builds --
the explicit measurement the controller required instead of an
architectural assertion that vocabulary refits are "safe." For
WATCHED-watched pairs specifically, no new source data is acquired
between v10 and v11 (checkpoint A2's live fetches only ever touch the
new candidate tconsts) -- so any score delta for these pairs is BY
CONSTRUCTION attributable to vocabulary refitting (one-hot index sets
widening as new candidates' genres/keywords/themes/countries enter the
population), never to new information about the pair itself. That
isolation is the whole point of comparing watched-only pairs rather
than pairs involving a candidate.
"""
from __future__ import annotations

import json
import os
import sys

import psycopg2

from pilot.similarity import SIMILARITY_COMPONENTS, SimilarityEngine

FIXED_WATCHED_PAIRS = [
    ("tt0028683", "tt0030287", "Camille / Jezebel"),
    ("tt0028683", "tt0025301", "Camille / Imitation of Life (1934)"),
    ("tt0015864", "tt0032484", "The Gold Rush / Foreign Correspondent"),
    ("tt0050539", "tt0120912", "The Incredible Shrinking Man / Men in Black II"),
    ("tt0120912", "tt0455944", "Men in Black II / The Equalizer"),
    ("tt0025301", "tt0052918", "Imitation of Life (1934) / Imitation of Life (1959)"),
]


def pg_conn():
    return psycopg2.connect(os.environ["FILM_COMPLETION_PG_DATABASE_URL"])


def score_pair(cur, build_id: str, a: str, b: str) -> dict:
    engine = SimilarityEngine(cur, build_id, [a, b])
    results = engine.recommend(a, top_n=5)
    for r in results:
        if r["tconst"] == b:
            return {"score": r["score"], "n_components_used": r["n_components_used"],
                    "component_scores": r["component_scores"]}
    return {"score": None, "n_components_used": 0, "component_scores": {c: None for c in SIMILARITY_COMPONENTS}}


def compare_builds(old_build_id: str, new_build_id: str, pairs=FIXED_WATCHED_PAIRS) -> list[dict]:
    conn = pg_conn()
    cur = conn.cursor()
    out = []
    for a, b, label in pairs:
        old = score_pair(cur, old_build_id, a, b)
        new = score_pair(cur, new_build_id, a, b)
        component_deltas = {}
        for c in SIMILARITY_COMPONENTS:
            ov, nv = old["component_scores"].get(c), new["component_scores"].get(c)
            if ov is None and nv is None:
                continue
            component_deltas[c] = {"old": ov, "new": nv, "delta": (nv - ov) if (ov is not None and nv is not None) else None,
                                    "availability_changed": (ov is None) != (nv is None)}
        out.append({
            "pair": label, "a": a, "b": b,
            "old_build": old_build_id, "new_build": new_build_id,
            "old_score": old["score"], "new_score": new["score"],
            "score_delta": (new["score"] - old["score"]) if (old["score"] is not None and new["score"] is not None) else None,
            "old_n_components": old["n_components_used"], "new_n_components": new["n_components_used"],
            "component_deltas": component_deltas,
        })
    conn.close()
    return out


if __name__ == "__main__":
    old_build_id, new_build_id = sys.argv[1], sys.argv[2]
    out_path = sys.argv[3] if len(sys.argv) > 3 else "fixed_pair_comparison.json"
    results = compare_builds(old_build_id, new_build_id)
    with open(out_path, "w") as f:
        json.dump(results, f, indent=2)
    for r in results:
        print(f"{r['pair']}: {r['old_score']} -> {r['new_score']} (delta {r['score_delta']})")

"""
Verify database integrity and print summary statistics.
"""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DB_PATH, DB_TABLES


def verify() -> None:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    print("=" * 40)
    print("  Database Verification")
    print("=" * 40)

    # ── Row counts ──
    print("\nTable row counts:")
    for table in DB_TABLES:
        c.execute(f"SELECT COUNT(*) FROM {table}")  # noqa: S608
        print(f"  {table:>12}: {c.fetchone()[0]:>12,}")

    # ── Watched breakdown ──
    c.execute("SELECT COUNT(*) FROM titles WHERE isWatched = 1")
    total_watched = c.fetchone()[0]
    print(f"\nWatched titles: {total_watched:,}")

    c.execute("""
        SELECT titleType, COUNT(*) AS cnt
        FROM titles WHERE isWatched = 1
        GROUP BY titleType ORDER BY cnt DESC
    """)
    print("\nWatched by type:")
    for row in c.fetchall():
        print(f"  {row[0]:>14}: {row[1]:,}")

    # ── Sample person lookup ──
    c.execute("""
        SELECT nconst, primaryName, birthYear
        FROM persons
        WHERE primaryName LIKE '%Kurosawa%'
        LIMIT 5
    """)
    results = c.fetchall()
    if results:
        print("\nSample search ('Kurosawa'):")
        for nconst, name, year in results:
            print(f"  {nconst}: {name} (b. {year})")

    # ── Most-credited watched person ──
    c.execute("""
        SELECT p.nconst, n.primaryName, COUNT(*) AS cnt
        FROM principals p
        JOIN persons n ON p.nconst = n.nconst
        JOIN titles t ON p.tconst = t.tconst
        WHERE t.isWatched = 1
        GROUP BY p.nconst
        ORDER BY cnt DESC
        LIMIT 1
    """)
    top = c.fetchone()
    if top:
        nconst, name, cnt = top
        print(f"\nMost-watched person: {name} ({nconst}) — {cnt} titles")
        c.execute("""
            SELECT t.primaryTitle, t.originalTitle, t.startYear, t.isWatched
            FROM principals p
            JOIN titles t ON p.tconst = t.tconst
            WHERE p.nconst = ?
            ORDER BY t.startYear
            LIMIT 10
        """, (nconst,))
        print("Sample filmography:")
        for title, orig, year, watched in c.fetchall():
            mark = "✓" if watched else "✗"
            display = f"{title}" + (f" / {orig}" if orig and orig != title else "")
            print(f"  [{mark}] {display} ({year})")

    conn.close()
    print("\n" + "=" * 40)
    print("  Verification complete")
    print("=" * 40)


if __name__ == "__main__":
    verify()

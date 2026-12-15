"""Check that a restored database matches its source: same tables, same row counts.

    uv run python scripts/compare_databases.py SOURCE_URL RESTORED_URL

Exits non-zero on any difference (used by CI to prove the backup/restore runbook).
"""

from __future__ import annotations

import sys

import psycopg

TABLES = "select tablename from pg_tables where schemaname = 'public' order by tablename"


def counts(url: str) -> dict[str, int]:
    url = url.replace("postgresql+psycopg:", "postgresql:")
    with psycopg.connect(url) as conn:
        names = [row[0] for row in conn.execute(TABLES)]
        result: dict[str, int] = {}
        for name in names:
            row = conn.execute(f'select count(*) from "{name}"').fetchone()  # noqa: S608 — catalog names
            result[name] = int(row[0]) if row else 0
        return result


def main(source: str, restored: str) -> int:
    a, b = counts(source), counts(restored)
    problems = [
        f"{t}: source {a.get(t)} rows, restored {b.get(t)}"
        for t in sorted(a.keys() | b.keys())
        if a.get(t) != b.get(t)
    ]
    for t in sorted(a):
        print(f"{t:32} {a[t]:>8}")
    if problems:
        print("MISMATCH:\n  " + "\n  ".join(problems))
        return 1
    print(f"OK: {len(a)} tables, {sum(a.values())} rows match")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    raise SystemExit(main(sys.argv[1], sys.argv[2]))

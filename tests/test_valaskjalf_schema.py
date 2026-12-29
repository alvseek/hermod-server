"""The test schema's search column is the one Munnin's migration builds.

``valaskjalf_schema.py`` copies the column, so a later change to Munnin's rule would leave the
search tests passing against a column the deployed store no longer has. This builds the copy,
reads what PostgreSQL made of it, then runs Munnin's own migration over the same tables and
compares again. Skipped where the migration file is not on this machine (CI checks out Hermod
alone).
"""

from __future__ import annotations

import os
from pathlib import Path

import psycopg
import pytest

from tests.valaskjalf_schema import make_store

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = Path("migrations_postgres") / "0006_search_weights.sql"


def _migration() -> Path | None:
    roots = [Path(os.environ["MUNNIN_MIGRATIONS"])] if os.getenv("MUNNIN_MIGRATIONS") else []
    roots.append(ROOT.parent / "agent-memory-server" / "src" / "munnin" / "data_entities")
    return next((root / MIGRATION for root in roots if (root / MIGRATION).is_file()), None)


def _search_shape(conn: psycopg.Connection) -> dict[str, object]:
    """Each table's generated search expression and index, as PostgreSQL stores them."""
    columns = conn.execute(
        "SELECT c.relname, pg_get_expr(d.adbin, d.adrelid), a.attgenerated "
        "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid "
        "JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
        "WHERE a.attname = 'search_tsv' AND c.relname IN ('memory_record', 'shared_record') "
        "ORDER BY c.relname"
    ).fetchall()
    indexes = conn.execute(
        "SELECT indexname, indexdef FROM pg_indexes "
        "WHERE tablename IN ('memory_record', 'shared_record') AND indexdef LIKE '%search_tsv%' "
        "ORDER BY indexname"
    ).fetchall()
    return {"columns": columns, "indexes": indexes}


def test_the_copied_search_column_matches_munnins_migration() -> None:
    url = os.getenv("HERMOD_PG_TEST_URL")
    if not url:
        pytest.skip("HERMOD_PG_TEST_URL not set")
    migration = _migration()
    if migration is None:
        pytest.skip("Munnin's 0006_search_weights.sql is not on this machine")
    make_store(url, user_id="alvi", agents=())
    with psycopg.connect(url) as conn:
        copied = _search_shape(conn)
        conn.execute(migration.read_text(encoding="utf-8"))
        migrated = _search_shape(conn)
        conn.rollback()
    assert len(copied["columns"]) == 2 and len(copied["indexes"]) == 2
    assert copied == migrated

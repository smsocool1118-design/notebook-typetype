from pathlib import Path

import pytest

from open_notebook.database import async_migrate


def test_discover_migrations_includes_latest_versions():
    up, down = async_migrate.discover_migrations()

    assert [migration.version for migration in up] == list(range(1, 23))
    assert up[-1].path.name == "22.surrealql"
    assert down[-1].path.name == "22_down.surrealql"
    assert all(len(migration.checksum) == 64 for migration in up)


def test_discover_migrations_rejects_gaps(tmp_path: Path, monkeypatch):
    (tmp_path / "1.surrealql").write_text("RETURN 1;", encoding="utf-8")
    (tmp_path / "3.surrealql").write_text("RETURN 3;", encoding="utf-8")
    monkeypatch.setattr(async_migrate, "MIGRATIONS_DIR", tmp_path)

    with pytest.raises(RuntimeError, match="continuous"):
        async_migrate.discover_migrations()


def test_migration_22_only_backfills_when_single_user():
    """Legacy-ownership backfill must be a no-op unless exactly one user exists."""
    sql = (async_migrate.MIGRATIONS_DIR / "22.surrealql").read_text(encoding="utf-8")

    backfill_lines = [
        line
        for line in sql.splitlines()
        if line.strip().upper().startswith("UPDATE")
    ]
    assert backfill_lines, "migration 22 should contain UPDATE statements"
    # Every backfill statement must guard on a single-user deployment so that
    # multi-tenant installs are never auto-assigned ambiguous ownership.
    for line in backfill_lines:
        assert "array::len((SELECT VALUE id FROM user)) = 1" in line
        assert "user_id IS NONE" in line

    for table in ("notebook", "source", "note", "source_embedding", "transformation"):
        assert f"UPDATE {table} " in sql

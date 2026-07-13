from pathlib import Path

import pytest

from open_notebook.database import async_migrate


def test_discover_migrations_includes_latest_versions():
    up, down = async_migrate.discover_migrations()

    assert [migration.version for migration in up] == list(range(1, 22))
    assert up[-1].path.name == "21.surrealql"
    assert down[-1].path.name == "21_down.surrealql"
    assert all(len(migration.checksum) == 64 for migration in up)


def test_discover_migrations_rejects_gaps(tmp_path: Path, monkeypatch):
    (tmp_path / "1.surrealql").write_text("RETURN 1;", encoding="utf-8")
    (tmp_path / "3.surrealql").write_text("RETURN 3;", encoding="utf-8")
    monkeypatch.setattr(async_migrate, "MIGRATIONS_DIR", tmp_path)

    with pytest.raises(RuntimeError, match="continuous"):
        async_migrate.discover_migrations()

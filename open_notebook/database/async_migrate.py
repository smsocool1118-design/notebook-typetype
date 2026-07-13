"""Asynchronous, checksum-verified SurrealDB migrations."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import List

from loguru import logger

from .repository import db_connection, repo_query

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
UP_MIGRATION_RE = re.compile(r"^(\d+)\.surrealql$")


class AsyncMigration:
    """A versioned migration loaded from disk."""

    def __init__(self, version: int, sql: str, checksum: str, path: Path) -> None:
        self.version = version
        self.sql = sql
        self.checksum = checksum
        self.path = path

    @classmethod
    def from_file(cls, version: int, file_path: Path) -> "AsyncMigration":
        raw_content = file_path.read_text(encoding="utf-8")
        lines = []
        for line in raw_content.splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("--"):
                lines.append(stripped)
        sql = " ".join(lines)
        checksum = hashlib.sha256(raw_content.encode("utf-8")).hexdigest()
        return cls(version, sql, checksum, file_path)

    async def run(self, bump: bool = True) -> None:
        try:
            async with db_connection() as connection:
                await connection.query(self.sql)
            if bump:
                await bump_version(self.version, self.checksum)
            else:
                await lower_version(self.version)
        except Exception as exc:
            logger.error(f"Migration {self.version} failed: {exc}")
            raise


def discover_migrations() -> tuple[List[AsyncMigration], List[AsyncMigration]]:
    """Discover migrations and reject gaps before touching the database."""
    numbered_paths: dict[int, Path] = {}
    for path in MIGRATIONS_DIR.iterdir():
        match = UP_MIGRATION_RE.match(path.name)
        if not match:
            continue
        version = int(match.group(1))
        if version in numbered_paths:
            raise RuntimeError(f"Duplicate migration version {version}")
        numbered_paths[version] = path

    versions = sorted(numbered_paths)
    expected = list(range(1, len(versions) + 1))
    if versions != expected:
        raise RuntimeError(
            f"Migration sequence must be continuous: expected {expected}, found {versions}"
        )

    up = [
        AsyncMigration.from_file(version, numbered_paths[version])
        for version in versions
    ]
    down = []
    for migration in up:
        down_path = MIGRATIONS_DIR / f"{migration.version}_down.surrealql"
        if down_path.exists():
            down.append(AsyncMigration.from_file(migration.version, down_path))
        else:
            down.append(AsyncMigration(migration.version, "", "", down_path))
    return up, down


class AsyncMigrationRunner:
    def __init__(
        self,
        up_migrations: List[AsyncMigration],
        down_migrations: List[AsyncMigration],
    ) -> None:
        self.up_migrations = up_migrations
        self.down_migrations = down_migrations

    async def run_all(self) -> None:
        current_version = await get_latest_version()
        for migration in self.up_migrations[current_version:]:
            logger.info(f"Running migration {migration.version}")
            await migration.run(bump=True)

    async def run_one_up(self) -> None:
        current_version = await get_latest_version()
        if current_version < len(self.up_migrations):
            await self.up_migrations[current_version].run(bump=True)

    async def run_one_down(self) -> None:
        current_version = await get_latest_version()
        if current_version <= 0:
            return
        migration = self.down_migrations[current_version - 1]
        if not migration.sql:
            raise RuntimeError(f"Migration {current_version} has no rollback file")
        await migration.run(bump=False)


class AsyncMigrationManager:
    def __init__(self) -> None:
        self.up_migrations, self.down_migrations = discover_migrations()
        self.runner = AsyncMigrationRunner(self.up_migrations, self.down_migrations)

    @property
    def latest_version(self) -> int:
        return len(self.up_migrations)

    async def get_current_version(self) -> int:
        return await get_latest_version()

    async def validate_applied_migrations(self) -> None:
        """Establish legacy checksums once, then enforce immutability."""
        applied = await get_all_versions()
        if not applied:
            return
        if max(int(row["version"]) for row in applied) > self.latest_version:
            raise RuntimeError("Database schema is newer than this application")

        for row in applied:
            version = int(row["version"])
            expected = self.up_migrations[version - 1].checksum
            stored = row.get("checksum")
            if stored and stored != expected:
                raise RuntimeError(
                    f"Applied migration {version} was modified after release"
                )
            if not stored:
                await repo_query(
                    "UPDATE type::thing('_sbl_migrations', $version) SET checksum = $checksum",
                    {"version": version, "checksum": expected},
                )

    async def needs_migration(self) -> bool:
        return await self.get_current_version() < self.latest_version

    async def run_migration_up(self) -> None:
        await self.validate_applied_migrations()
        current_version = await self.get_current_version()
        logger.info(f"Current version before migration: {current_version}")
        if current_version < self.latest_version:
            await self.runner.run_all()
            logger.info(
                f"Migration successful. New version: {await self.get_current_version()}"
            )


async def get_latest_version() -> int:
    versions = await get_all_versions()
    return max((int(version["version"]) for version in versions), default=0)


async def get_all_versions() -> List[dict]:
    return await repo_query("SELECT * FROM _sbl_migrations ORDER BY version;")


async def bump_version(version: int, checksum: str) -> None:
    current_version = await get_latest_version()
    if version != current_version + 1:
        raise RuntimeError(
            f"Cannot apply migration {version} after database version {current_version}"
        )
    await repo_query(
        "CREATE type::thing('_sbl_migrations', $version) "
        "SET version = $version, checksum = $checksum, applied_at = time::now();",
        {"version": version, "checksum": checksum},
    )


async def lower_version(version: int) -> None:
    current_version = await get_latest_version()
    if current_version != version:
        raise RuntimeError(
            f"Cannot roll back migration {version} from version {current_version}"
        )
    await repo_query(
        "DELETE type::thing('_sbl_migrations', $version);",
        {"version": version},
    )

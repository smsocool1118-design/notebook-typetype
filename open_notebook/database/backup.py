"""Pre-migration backups for local and container deployments."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from open_notebook.config import DATA_FOLDER, LANGGRAPH_CHECKPOINT_FILE, UPLOADS_FOLDER

from .repository import get_database_password, get_database_url


def _get_export_endpoint() -> str:
    """Convert the application's WebSocket URL to the CLI's HTTP endpoint."""
    endpoint = get_database_url().strip()
    if endpoint.startswith("ws://"):
        endpoint = "http://" + endpoint.removeprefix("ws://")
    elif endpoint.startswith("wss://"):
        endpoint = "https://" + endpoint.removeprefix("wss://")
    return endpoint.removesuffix("/rpc")


def _find_surreal_binary() -> str | None:
    configured = os.getenv("SURREAL_BIN")
    if configured and Path(configured).exists():
        return configured
    discovered = shutil.which("surreal")
    if discovered:
        return discovered
    local_app_data = os.getenv("LOCALAPPDATA")
    if local_app_data:
        windows_binary = Path(local_app_data) / "SurrealDB" / "surreal.exe"
        if windows_binary.exists():
            return str(windows_binary)
    return None


async def _create_backup(prefix: str) -> Path:
    """Export the database, uploads, and persistent chat checkpoints."""
    binary = _find_surreal_binary()
    if not binary:
        raise RuntimeError(
            "Cannot create migration backup because the SurrealDB CLI was not found"
        )

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_dir = Path(DATA_FOLDER) / "backups" / f"{prefix}-{timestamp}"
    backup_dir.mkdir(parents=True, exist_ok=False)
    export_path = backup_dir / "database.surql"

    env = os.environ.copy()
    env["SURREAL_USER"] = os.getenv("SURREAL_USER", "root")
    env["SURREAL_PASS"] = get_database_password() or ""
    command = [
        binary,
        "export",
        "--endpoint",
        _get_export_endpoint(),
        "--namespace",
        os.getenv("SURREAL_NAMESPACE", "open_notebook"),
        "--database",
        os.getenv("SURREAL_DATABASE", "open_notebook"),
        str(export_path),
    ]

    def run_export() -> None:
        result = subprocess.run(
            command,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "unknown error").strip()
            raise RuntimeError(f"SurrealDB export failed: {detail}")

    try:
        await asyncio.to_thread(run_export)
        uploads = Path(UPLOADS_FOLDER)
        if uploads.exists() and any(uploads.iterdir()):
            shutil.make_archive(str(backup_dir / "uploads"), "zip", uploads)
        checkpoint = Path(LANGGRAPH_CHECKPOINT_FILE)
        if checkpoint.exists():
            checkpoint_backup = backup_dir / "chat-checkpoints.sqlite"

            def backup_checkpoints() -> None:
                with sqlite3.connect(checkpoint) as source_db:
                    with sqlite3.connect(checkpoint_backup) as target_db:
                        source_db.backup(target_db)

            await asyncio.to_thread(backup_checkpoints)
        manifest = {
            "format_version": 1,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "database": export_path.name,
            "uploads": "uploads.zip" if (backup_dir / "uploads.zip").exists() else None,
            "chat_checkpoints": (
                "chat-checkpoints.sqlite"
                if (backup_dir / "chat-checkpoints.sqlite").exists()
                else None
            ),
        }
        (backup_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=True, indent=2), encoding="utf-8"
        )
    except Exception:
        shutil.rmtree(backup_dir, ignore_errors=True)
        raise
    return backup_dir


async def create_pre_migration_backup(current: int, target: int) -> Path:
    """Export all local data before a schema migration."""
    return await _create_backup(f"v{current}-to-v{target}")


async def create_manual_backup() -> Path:
    """Create a user-requested local backup."""
    return await _create_backup("manual")


def list_backups() -> list[dict[str, object]]:
    root = Path(DATA_FOLDER) / "backups"
    if not root.exists():
        return []
    backups: list[dict[str, object]] = []
    for directory in sorted(root.iterdir(), reverse=True):
        if not directory.is_dir() or not (directory / "manifest.json").exists():
            continue
        total_size = sum(
            path.stat().st_size for path in directory.rglob("*") if path.is_file()
        )
        backups.append(
            {
                "id": directory.name,
                "size_bytes": total_size,
                "created_at": datetime.fromtimestamp(
                    directory.stat().st_ctime, timezone.utc
                ).isoformat(),
            }
        )
    return backups

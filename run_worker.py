#!/usr/bin/env python3
"""
Startup script for the Open Notebook background worker.

This wrapper makes the surreal-commands worker safe to run on Windows
consoles that default to non-UTF-8 encodings.
"""

import asyncio
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import surreal_commands.core.worker as worker_module
from dotenv import load_dotenv
from rich.console import Console

from open_notebook.database.repository import repo_upsert

WORKER_HEARTBEAT_INTERVAL_SECONDS = 5


async def _write_worker_heartbeat() -> None:
    await repo_upsert(
        "system_runtime",
        "system_runtime:worker",
        {
            "component": "worker",
            "status": "running",
            "pid": os.getpid(),
            "heartbeat_at": datetime.now(timezone.utc),
        },
    )


def start_worker_heartbeat() -> None:
    """Keep a lightweight database heartbeat while the worker is alive."""
    async def heartbeat_forever() -> None:
        while True:
            try:
                await _write_worker_heartbeat()
            except Exception as exc:
                print(f"Worker heartbeat failed: {exc}", file=sys.stderr)
            await asyncio.sleep(WORKER_HEARTBEAT_INTERVAL_SECONDS)

    def heartbeat_loop() -> None:
        asyncio.run(heartbeat_forever())

    threading.Thread(
        target=heartbeat_loop,
        name="worker-heartbeat",
        daemon=True,
    ).start()


def configure_utf8_output() -> None:
    """Best-effort UTF-8 reconfiguration for Windows console/file output."""
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def configure_worker_console() -> None:
    """Use a UTF-8-friendly Rich console on Windows."""
    worker_module.console = Console(
        file=sys.stdout,
        stderr=False,
        force_terminal=False,
        color_system=None,
        no_color=True,
        legacy_windows=False,
        emoji=False,
        safe_box=True,
    )


if __name__ == "__main__":
    current_dir = Path(__file__).parent
    sys.path.insert(0, str(current_dir))
    load_dotenv(current_dir / ".env")
    configure_utf8_output()
    configure_worker_console()

    debug = os.getenv("WORKER_DEBUG", "false").lower() == "true"
    max_tasks = int(os.getenv("WORKER_MAX_TASKS", "5"))
    modules = [
        module.strip()
        for module in os.getenv(
            "WORKER_IMPORT_MODULES",
            "commands.embedding_commands,commands.source_commands,"
            "commands.podcast_commands,commands.example_commands",
        ).split(",")
        if module.strip()
    ]

    print("Starting Open Notebook worker")
    print(f"Debug mode: {debug}")
    print(f"Max tasks: {max_tasks}")
    print(f"Import modules: {', '.join(modules)}")

    start_worker_heartbeat()

    worker_module.run_worker(
        debug=debug,
        max_tasks=max_tasks,
        import_modules=modules,
    )

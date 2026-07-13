"""Manage the Windows local development services as detached processes."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
LOG_DIR = ROOT / "logs"
PID_DIR = ROOT / "data" / "run"
SURREAL_VERSION = "2.6.5"
SURREAL_EXE = Path(os.getenv("LOCALAPPDATA", "")) / "SurrealDB" / "surreal.exe"
CREATE_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
    subprocess, "CREATE_NEW_PROCESS_GROUP", 0
)


def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def pid_path(name: str) -> Path:
    return PID_DIR / f"{name}.pid"


def pid_running(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            return bool(
                kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                and exit_code.value == 259
            )
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def managed_process_running(name: str) -> bool:
    path = pid_path(name)
    if not path.exists():
        return False
    try:
        running = pid_running(int(path.read_text(encoding="ascii").strip()))
        if not running:
            path.unlink(missing_ok=True)
        return running
    except (OSError, ValueError):
        path.unlink(missing_ok=True)
        return False


def spawn(
    name: str,
    command: list[str],
    cwd: Path,
    port: int,
    env: dict[str, str] | None = None,
) -> None:
    if port_open(port):
        print(f"{name}: already ready on port {port}")
        return

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    PID_DIR.mkdir(parents=True, exist_ok=True)
    stdout = (LOG_DIR / f"{name}.out.log").open("w", encoding="utf-8")
    stderr = (LOG_DIR / f"{name}.err.log").open("w", encoding="utf-8")
    try:
        process = subprocess.Popen(
            command,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            creationflags=CREATE_FLAGS,
            env=env,
        )
    finally:
        stdout.close()
        stderr.close()
    pid_path(name).write_text(str(process.pid), encoding="ascii")
    print(f"{name}: starting (pid {process.pid})")


def wait_for_services(database_port: int, timeout: int = 60) -> bool:
    deadline = time.monotonic() + timeout
    required = {"SurrealDB": database_port, "API": 5055, "Frontend": 3000}
    while time.monotonic() < deadline:
        if all(port_open(port) for port in required.values()):
            return True
        time.sleep(0.5)
    return False


def wait_for_port(port: int, timeout: int = 30) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if port_open(port):
            return True
        time.sleep(0.25)
    return False


def wait_for_url(url: str, timeout: int = 30, contains: str | None = None) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:  # noqa: S310
                body = response.read().decode("utf-8", errors="replace")
                if response.status == 200 and (contains is None or contains in body.lower()):
                    return True
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(0.25)
    return False


def frontend_build_required() -> bool:
    build_id = FRONTEND / ".next" / "BUILD_ID"
    if not build_id.exists():
        return True
    build_mtime = build_id.stat().st_mtime
    candidates = [
        FRONTEND / "next.config.ts",
        FRONTEND / "package.json",
        FRONTEND / "package-lock.json",
        FRONTEND / "postcss.config.mjs",
        FRONTEND / "tailwind.config.ts",
        FRONTEND / "tsconfig.json",
    ]
    for directory in (FRONTEND / "src", FRONTEND / "public"):
        if directory.exists():
            candidates.extend(path for path in directory.rglob("*") if path.is_file())
    return any(path.exists() and path.stat().st_mtime > build_mtime for path in candidates)


def ensure_frontend_build(node: str) -> bool:
    next_cli = FRONTEND / "node_modules" / "next" / "dist" / "bin" / "next"
    if frontend_build_required():
        print("frontend: creating production build")
        result = subprocess.run(
            [node, str(next_cli), "build"],
            cwd=FRONTEND,
            check=False,
        )
        if result.returncode != 0:
            print("Frontend build failed.", file=sys.stderr)
            return False

    standalone = FRONTEND / ".next" / "standalone"
    if not (standalone / "server.js").exists():
        print("Standalone frontend build is incomplete.", file=sys.stderr)
        return False
    asset_copies = (
        (FRONTEND / ".next" / "static", standalone / ".next" / "static"),
        (FRONTEND / "public", standalone / "public"),
    )
    for source, destination in asset_copies:
        if destination.exists():
            shutil.rmtree(destination)
        if source.exists():
            shutil.copytree(source, destination)
    return True


def surreal_port() -> int:
    port_file = PID_DIR / "surrealdb.port"
    if port_file.exists():
        try:
            saved = int(port_file.read_text(encoding="ascii").strip())
            if wait_for_url(
                f"http://127.0.0.1:{saved}/version", timeout=1, contains="surrealdb"
            ):
                return saved
        except ValueError:
            pass
    for port in range(8000, 8100):
        if not port_open(port):
            return port
        if wait_for_url(
            f"http://127.0.0.1:{port}/version", timeout=1, contains="surrealdb"
        ):
            return port
    raise RuntimeError("No available local port for SurrealDB")


def start() -> int:
    failures = doctor(quiet=True)
    if failures:
        print("Run scripts\\doctor.ps1 for prerequisite details.", file=sys.stderr)
        return 1

    python = str(ROOT / ".venv" / "Scripts" / "python.exe")
    node = shutil.which("node.exe") or shutil.which("node") or "node.exe"
    database = ROOT / "surreal_data" / "mydatabase.db"
    database_port = surreal_port()
    PID_DIR.mkdir(parents=True, exist_ok=True)
    (PID_DIR / "surrealdb.port").write_text(str(database_port), encoding="ascii")
    service_env = os.environ.copy()
    service_env["SURREAL_URL"] = f"ws://127.0.0.1:{database_port}/rpc"
    service_env["API_RELOAD"] = "false"
    spawn(
        "surrealdb",
        [
            str(SURREAL_EXE),
            "start",
            "--log",
            "info",
            "--user",
            "root",
            "--pass",
            "root",
            "--bind",
            f"127.0.0.1:{database_port}",
            f"rocksdb:{database}",
        ],
        ROOT,
        database_port,
    )
    if not wait_for_url(
        f"http://127.0.0.1:{database_port}/version",
        contains="surrealdb",
    ):
        print("SurrealDB did not become ready. Check logs/surrealdb.err.log.", file=sys.stderr)
        return 1

    spawn("api", [python, "run_api.py"], ROOT, 5055, env=service_env)
    if not wait_for_url("http://127.0.0.1:5055/health/live", timeout=45):
        print("API did not become ready. Check logs/api.err.log.", file=sys.stderr)
        return 1

    if managed_process_running("worker"):
        print("worker: already running")
    else:
        spawn("worker", [python, "run_worker.py"], ROOT, 65534, env=service_env)
    if port_open(3000):
        print("frontend: already ready on port 3000")
    else:
        if not ensure_frontend_build(node):
            return 1
        frontend_env = os.environ.copy()
        frontend_env["PORT"] = "3000"
        frontend_env["HOSTNAME"] = "127.0.0.1"
        spawn(
            "frontend",
            [node, str(FRONTEND / "start-server.js")],
            FRONTEND,
            3000,
            env=frontend_env,
        )

    if not wait_for_services(database_port):
        print("Services did not become ready. Check the logs directory.", file=sys.stderr)
        return 1
    readiness_deadline = time.monotonic() + 20
    while time.monotonic() < readiness_deadline:
        readiness = read_readiness()
        if readiness and readiness.get("status") == "ready":
            break
        time.sleep(0.5)
    print("Open Notebook is ready: http://127.0.0.1:3000/notebooks")
    return status()


def stop() -> int:
    for name in ("frontend", "worker", "api", "surrealdb"):
        path = pid_path(name)
        if not path.exists():
            continue
        try:
            pid = int(path.read_text(encoding="ascii").strip())
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if result.returncode == 0:
                print(f"{name}: stopped")
        finally:
            path.unlink(missing_ok=True)
    (PID_DIR / "surrealdb.port").unlink(missing_ok=True)
    return 0


def read_readiness() -> dict[str, object] | None:
    try:
        with urllib.request.urlopen(  # noqa: S310 - fixed loopback URL
            "http://127.0.0.1:5055/health/ready", timeout=3
        ) as response:
            return json.load(response)
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return None


def status() -> int:
    database_port = surreal_port()
    states = {
        "Frontend": port_open(3000),
        "API": port_open(5055),
        f"SurrealDB ({database_port})": wait_for_url(
            f"http://127.0.0.1:{database_port}/version",
            timeout=1,
            contains="surrealdb",
        ),
    }
    for name, ready in states.items():
        print(f"{name}: {'ready' if ready else 'stopped'}")
    readiness = read_readiness()
    if readiness:
        print(json.dumps(readiness, ensure_ascii=False, indent=2, default=str))
    else:
        print("API readiness details unavailable.")
    return (
        0
        if all(states.values()) and readiness and readiness.get("status") == "ready"
        else 1
    )


def doctor(quiet: bool = False) -> int:
    checks = {
        "Python environment": ROOT / ".venv" / "Scripts" / "python.exe",
        "Environment file": ROOT / ".env",
        "Frontend dependencies": FRONTEND / "node_modules",
        f"SurrealDB {SURREAL_VERSION}": SURREAL_EXE,
    }
    failures = 0
    for label, path in checks.items():
        available = path.exists()
        failures += not available
        if not quiet:
            print(f"{label}: {'available' if available else f'missing ({path})'}")
    for command in ("node",):
        available = shutil.which(command) is not None
        failures += not available
        if not quiet:
            print(f"{command}: {'available' if available else 'missing'}")
    if not quiet:
        print("Local prerequisites look good." if not failures else "Prerequisites missing.")
    return int(failures)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("start", "stop", "status", "doctor"))
    args = parser.parse_args()
    return {"start": start, "stop": stop, "status": status, "doctor": doctor}[
        args.action
    ]()


if __name__ == "__main__":
    raise SystemExit(main())

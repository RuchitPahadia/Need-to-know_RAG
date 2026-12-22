"""Loopback-only PostgreSQL 16 + pgvector stand-in for the Windows no-Docker dev stack (docs/WINDOWS.md).

Run by `scripts/dev_stack.ps1` with the interpreter of a venv that holds the hash-pinned `pgserver` wheel. pgserver is
used only as a source of the bundled PostgreSQL binaries: `pgserver.get_server()` would pick a random port, force trust
authentication and tie the server to this process, none of which fits a fixed, documented stack. This script instead:

* initialises `<devstack>/pgdata` once (superuser `nkrag`, scram-sha-256 password authentication),
* starts `postgres.exe` bound to 127.0.0.1 only, on a fixed port (default 51337),
* creates the `nkrag` database and the `vector` extension idempotently,
* writes a JSON pidfile (this interpreter, the postmaster) once the server accepts connections,
* stops the server cleanly (`pg_ctl stop -m fast`) when the sentinel file appears, on Ctrl-C/Ctrl-Break or SIGTERM.

Standard library only. The credentials are the local-development defaults of infra/docker-compose.yml, not secrets.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HOST = "127.0.0.1"  # never anything else: the stand-in must not be reachable from the network
DEFAULT_PORT = 51337
DB_USER = "nkrag"
DB_PASSWORD = "nkrag"  # local-development default, identical to infra/docker-compose.yml
DB_NAME = "nkrag"
START_TIMEOUT_S = 60.0
STOP_TIMEOUT_S = 30.0
POLL_S = 0.5


def log(message: str) -> None:
    print(f"[pg_standin] {message}", flush=True)  # status text only: never queries, rows or credentials


def in_onedrive(path: Path) -> bool:
    """Same rule as dev_stack.ps1: a `\\OneDrive*\\` path segment, or inside a %OneDrive*% root."""
    full = str(path.resolve()).replace("/", "\\").rstrip("\\") + "\\"
    if re.search(r"\\onedrive[^\\]*\\", full, re.IGNORECASE):
        return True
    for name in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        root = os.environ.get(name)
        if root and full.lower().startswith(root.replace("/", "\\").rstrip("\\").lower() + "\\"):
            return True
    return False


def refuse_onedrive(path: Path, what: str) -> None:
    if in_onedrive(path):
        raise SystemExit(f"refusing {what} {path}: it resolves into OneDrive (sync would corrupt a live database)")


def pg_bin_dir() -> Path:
    """Locate pgserver's bundled binaries without importing the package (importing it pulls in psutil and friends)."""
    spec = importlib.util.find_spec("pgserver")
    if spec is None or not spec.submodule_search_locations:
        raise SystemExit("pgserver is not installed in this interpreter (dev_stack.ps1 installs the pinned wheel)")
    bin_dir = Path(next(iter(spec.submodule_search_locations))) / "pginstall" / "bin"
    if not (bin_dir / "postgres.exe").is_file():
        raise SystemExit(f"postgres.exe not found under {bin_dir}")
    return bin_dir


def run_tool(bin_dir: Path, name: str, *args: str, env: dict[str, str] | None = None, timeout: float = 120) -> str:
    result = subprocess.run(
        [str(bin_dir / f"{name}.exe"), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env={**os.environ, **(env or {})},
    )
    if result.returncode != 0:
        # Server tools print diagnostics, not user data; keep stderr to help the operator.
        raise SystemExit(f"{name} failed ({result.returncode}): {result.stderr.strip()[:2000]}")
    return result.stdout


def init_cluster(bin_dir: Path, pgdata: Path) -> None:
    if (pgdata / "PG_VERSION").is_file():
        log("pgdata already initialised")
        return
    pgdata.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", suffix=".pw", delete=False, dir=pgdata.parent) as handle:
        handle.write(DB_PASSWORD + "\n")
        pwfile = Path(handle.name)
    try:
        run_tool(
            bin_dir,
            "initdb",
            "-D",
            str(pgdata),
            "-U",
            DB_USER,
            "--auth=scram-sha-256",
            f"--pwfile={pwfile}",
            "--encoding=UTF8",
        )
    finally:
        pwfile.unlink(missing_ok=True)
    log("initialised pgdata (superuser nkrag, scram-sha-256)")


def pg_isready(bin_dir: Path, port: int) -> bool:
    result = subprocess.run(
        [str(bin_dir / "pg_isready.exe"), "-h", HOST, "-p", str(port), "-t", "2"],
        capture_output=True,
        check=False,
        timeout=10,
    )
    return result.returncode == 0


def psql(bin_dir: Path, port: int, database: str, sql_text: str) -> str:
    return run_tool(
        bin_dir,
        "psql",
        "-h",
        HOST,
        "-p",
        str(port),
        "-U",
        DB_USER,
        "-d",
        database,
        "-v",
        "ON_ERROR_STOP=1",
        "-X",
        "-A",
        "-t",
        "-c",
        sql_text,
        env={"PGPASSWORD": DB_PASSWORD},
    )


def ensure_database(bin_dir: Path, port: int) -> str:
    if not psql(bin_dir, port, "postgres", f"SELECT 1 FROM pg_database WHERE datname = '{DB_NAME}'").strip():
        psql(bin_dir, port, "postgres", f'CREATE DATABASE "{DB_NAME}"')
        log(f"created database {DB_NAME}")
    psql(bin_dir, port, DB_NAME, "CREATE EXTENSION IF NOT EXISTS vector")
    return psql(
        bin_dir,
        port,
        DB_NAME,
        "SELECT current_setting('server_version') || ' / pgvector ' || extversion "
        "FROM pg_extension WHERE extname = 'vector'",
    ).strip()


def read_postmaster_pid(pgdata: Path) -> int | None:
    try:
        return int((pgdata / "postmaster.pid").read_text(encoding="utf-8").splitlines()[0])
    except (OSError, ValueError, IndexError):
        return None


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)


def stop_requested(sentinel: Path, stop_flag: dict[str, bool]) -> bool:
    return stop_flag["stop"] or sentinel.exists()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--devstack-dir", required=True, type=Path)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)

    devstack: Path = args.devstack_dir.resolve()
    pgdata = devstack / "pgdata"
    run_dir = devstack / "run"
    pidfile = run_dir / "pg_standin.json"
    sentinel = run_dir / "pg_standin.stop"
    for path, what in ((devstack, "DEVSTACK_DIR"), (pgdata, "data dir")):
        refuse_onedrive(path, what)  # before anything is created or opened
    run_dir.mkdir(parents=True, exist_ok=True)
    (devstack / "logs").mkdir(parents=True, exist_ok=True)
    # The launcher passes no redirected handles (see dev_stack.ps1), so this process writes its own log.
    sys.stdout = sys.stderr = (devstack / "logs" / "pg_standin.log").open("a", buffering=1, encoding="utf-8")
    sentinel.unlink(missing_ok=True)
    pidfile.unlink(missing_ok=True)

    bin_dir = pg_bin_dir()
    init_cluster(bin_dir, pgdata)

    stop_flag = {"stop": False}

    def request_stop(_signum: int, _frame: object) -> None:
        stop_flag["stop"] = True

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is not None:
            signal.signal(sig, request_stop)

    # A postmaster.pid left behind by a crash is removed by postgres itself when the recorded PID is dead.
    server_log = (devstack / "logs" / "postgres.log").open("ab")
    server = subprocess.Popen(
        [
            str(bin_dir / "postgres.exe"),
            "-D",
            str(pgdata),
            "-h",
            HOST,
            "-p",
            str(args.port),
            "-c",
            f"listen_addresses={HOST}",
        ],
        stdout=server_log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + START_TIMEOUT_S
        while not pg_isready(bin_dir, args.port):
            if server.poll() is not None:
                raise SystemExit(f"postgres exited during start (code {server.returncode}); see logs/postgres.log")
            if time.monotonic() > deadline:
                raise SystemExit("postgres did not accept connections in time")
            time.sleep(POLL_S)
        version = ensure_database(bin_dir, args.port)
        write_json_atomic(
            pidfile,
            {
                "pid": os.getpid(),
                "postmaster_pid": server.pid,
                "postmaster_file_pid": read_postmaster_pid(pgdata),
                "port": args.port,
                "host": HOST,
                "pgdata": str(pgdata),
                "version": version,
                "state": "ready",
            },
        )
        log(f"ready on {HOST}:{args.port} ({version})")
        while server.poll() is None and not stop_requested(sentinel, stop_flag):
            time.sleep(POLL_S)
        if server.poll() is not None:
            log(f"postgres exited unexpectedly (code {server.returncode})")
            return 1
    finally:
        with contextlib.suppress(OSError):
            pidfile.unlink()
        if server.poll() is None:
            log("stopping postgres (fast shutdown)")
            subprocess.run(
                [str(bin_dir / "pg_ctl.exe"), "stop", "-D", str(pgdata), "-m", "fast", "-w", "-t", "20"],
                capture_output=True,
                check=False,
                timeout=STOP_TIMEOUT_S + 10,
            )
            try:
                server.wait(timeout=STOP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                server.kill()
        server_log.close()
        sentinel.unlink(missing_ok=True)
    log("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())

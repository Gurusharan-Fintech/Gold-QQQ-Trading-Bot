"""Five-minute watchdog for the read-only live P&L service.

Checks the HTTP health of 127.0.0.1:8765/api and restarts the single
pythonw.exe service only when the endpoint is unhealthy or stale. It never
sends a broker request or modifies an order.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
PYTHONW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
SERVER = ROOT / "src" / "live_pnl_server.py"
LOG = ROOT / "logs" / "live_pnl_service.log"
WATCHDOG_LOG = ROOT / "logs" / "live_pnl_watchdog.log"
HOST = "127.0.0.1"
PORT = 8765
HEALTH_URL = f"http://{HOST}:{PORT}/api"
HEALTH_TIMEOUT = 15.0
MAX_AGE_SECONDS = 120
MAX_LOG_LINES = 2000

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")


def health_check(timeout: float = HEALTH_TIMEOUT) -> tuple[bool, str, float]:
    """Return (healthy, reason, latency_seconds) for the live /api endpoint."""
    started = time.monotonic()
    try:
        request = Request(HEALTH_URL, headers={"Accept": "application/json"})
        with urlopen(request, timeout=timeout) as response:
            raw = response.read()
        payload = json.loads(raw.decode("utf-8"))
        latency = round(time.monotonic() - started, 3)
        if not isinstance(payload, dict):
            return False, "payload is not a JSON object", latency
        if payload.get("ok") is not True:
            return False, f"ok is not true: {str(payload.get('error', ''))[:100]}", latency
        generated = datetime.fromisoformat(str(payload.get("generated_at", "")))
        if generated.tzinfo is None:
            generated = generated.replace(tzinfo=timezone.utc)
        age = abs(
            (datetime.now(timezone.utc) - generated.astimezone(timezone.utc)).total_seconds()
        )
        if age > MAX_AGE_SECONDS:
            return False, f"stale generated_at ({age:.1f}s old)", latency
        return True, f"fresh age={age:.1f}s", latency
    except (URLError, TimeoutError, OSError, ValueError, KeyError, TypeError) as exc:
        return (
            False,
            f"{type(exc).__name__}: {str(exc)[:120]}",
            round(time.monotonic() - started, 3),
        )


def listening() -> bool:
    """True when a healthy, fresh /api response is served on 127.0.0.1:8765."""
    return health_check()[0]


def _netstat_pid() -> int | None:
    """Return the PID listening on PORT from netstat output, if any."""
    try:
        result = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
    except Exception:
        return None
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[3].upper() != "LISTENING":
            continue
        local = parts[1]
        if local.endswith(f":{PORT}") and local.split(":")[0].lstrip("[") in (
            HOST,
            "0.0.0.0",
            "::",
            "",
        ):
            try:
                return int(parts[4])
            except ValueError:
                continue
    return None


def listener_pid() -> int | None:
    """Find the PID listening on PORT using psutil when available, netstat otherwise."""
    try:
        import psutil  # type: ignore[import-not-found]

        for conn in psutil.net_connections(kind="inet"):
            if (
                conn.laddr
                and conn.laddr.port == PORT
                and conn.status == psutil.CONN_LISTEN
                and conn.pid
            ):
                return int(conn.pid)
    except Exception:
        pass
    return _netstat_pid()


def _process_name(pid: int) -> str:
    """Return the lower-case executable name for a Windows PID."""
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
        rows = list(csv.reader(io.StringIO(result.stdout)))
        if rows and rows[0]:
            return rows[0][0].strip().lower()
    except Exception:
        pass
    return ""


def stop_stale_listener(pid: int) -> bool:
    """Stop exactly one stale pythonw.exe PID; never touch any other process."""
    name = _process_name(pid)
    if name != "pythonw.exe":
        print(f"Refusing to stop PID {pid}: process is {name or 'unknown'}, not pythonw.exe")
        return False
    try:
        result = subprocess.run(
            ["taskkill", "/F", "/PID", str(pid)],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
    except Exception as exc:
        print(f"Failed to stop PID {pid}: {type(exc).__name__}: {exc}")
        return False
    return result.returncode == 0


def port_free() -> bool:
    """True when nothing is bound to HOST:PORT."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((HOST, PORT))
            return True
        except OSError:
            return False


def wait_for_port_free(timeout: float = 10.0) -> bool:
    """Wait until the stale listener releases the port."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if port_free():
            return True
        time.sleep(0.25)
    return port_free()


def start_service() -> bool:
    """Launch one detached no-console service process and wait for healthy /api."""
    LOG.parent.mkdir(parents=True, exist_ok=True)
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    with LOG.open("a", encoding="utf-8") as handle:
        subprocess.Popen(
            [str(PYTHONW), str(SERVER)],
            cwd=str(ROOT),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            creationflags=flags,
            close_fds=True,
        )
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        time.sleep(0.5)
        healthy, _, _ = health_check(timeout=5.0)
        if healthy:
            return True
    return False


def append_watchdog_log(outcome: str, latency: float, detail: str = "") -> None:
    """Append one short outcome line and cap the log at the last 2000 lines."""
    WATCHDOG_LOG.parent.mkdir(parents=True, exist_ok=True)
    line = (
        f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} "
        f"outcome={outcome} latency={latency:.3f}s"
    )
    if detail:
        line += " " + " ".join(str(detail).split())[:200]
    with WATCHDOG_LOG.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    lines = WATCHDOG_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    if len(lines) > MAX_LOG_LINES:
        WATCHDOG_LOG.write_text(
            "\n".join(lines[-MAX_LOG_LINES:]) + "\n", encoding="utf-8"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Health-check and supervise the local read-only P&L service"
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Check /api health only; exit 0 when healthy, 1 otherwise",
    )
    args = parser.parse_args(argv)

    started = time.monotonic()
    healthy, reason, latency = health_check()
    if args.check_only:
        outcome = "check_only_healthy" if healthy else "check_only_unhealthy"
        append_watchdog_log(outcome, latency, reason)
        print(f"P&L service {outcome}: {reason} ({latency:.3f}s)")
        return 0 if healthy else 1

    if healthy:
        append_watchdog_log("healthy", latency, reason)
        print(f"P&L service healthy ({latency:.3f}s)")
        return 0

    pid = listener_pid()
    detail = f"unhealthy: {reason}; listener_pid={pid}"
    if pid is not None:
        if not stop_stale_listener(pid):
            append_watchdog_log("stop_failed", time.monotonic() - started, detail)
            print(f"P&L watchdog stop_failed: {detail}")
            return 1
        detail += "; stopped stale PID"
        if not wait_for_port_free():
            append_watchdog_log("port_busy", time.monotonic() - started, detail)
            print(f"P&L watchdog port_busy: {detail}")
            return 1
    elif not port_free():
        append_watchdog_log("port_busy", time.monotonic() - started, detail)
        print(f"P&L watchdog port_busy: {detail}")
        return 1

    if start_service():
        outcome = "restarted" if pid is not None else "started"
        append_watchdog_log(outcome, time.monotonic() - started, detail)
        print(f"P&L service {outcome} ({time.monotonic() - started:.3f}s)")
        return 0

    append_watchdog_log("start_failed", time.monotonic() - started, detail)
    print(f"P&L service start_failed: {detail}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

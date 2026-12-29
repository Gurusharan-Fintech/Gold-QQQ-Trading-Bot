"""Publish the local read-only P&L feed to the public live relay.

Reads the local service at 127.0.0.1:8765/api (no credentials are read or
written here) and pushes the sanitized JSON to a public push topic. The
public dashboard proxy listens on that topic and serves it with no-store.
Read-only with respect to the broker.

Usage: python publish_public_snapshot.py [--once] [--interval 5]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOG = ROOT / "logs" / "public_snapshot_publisher.log"
LOCK = ROOT / "logs" / "public_snapshot_publisher.lock"
API = "http://127.0.0.1:8765/api"
TOPIC = "gold-qqq-live-f4f3bd316520cb8887a76fc0"
RELAY = f"https://ntfy.sh/{TOPIC}"
PUBLIC_KEYS = [
    "account", "daily_pnl", "error", "generated_at", "market_open", "ok",
    "open_orders", "portfolio_history", "positions", "starting_balance",
    "summary", "tracked_positions", "trades", "warnings",
]
MAX_LOG_LINES = 2000


def log(message: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = []
    if LOG.exists():
        try:
            lines = LOG.read_text(encoding="utf-8").splitlines()[-MAX_LOG_LINES:]
        except OSError:
            lines = []
    lines.append(f"{stamp} {message}")
    try:
        LOG.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


def publish_once() -> bool:
    try:
        with urllib.request.urlopen(API, timeout=20) as response:
            payload = json.load(response)
    except Exception as exc:
        log(f"publish failed: {type(exc).__name__}: {str(exc)[:160]}")
        return False
    if not payload.get("ok"):
        log("publish skipped: local payload ok is false")
        return False
    public = {key: payload[key] for key in PUBLIC_KEYS if key in payload}
    body = json.dumps(public, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        RELAY, data=body, method="POST",
        headers={"Content-Type": "text/plain; charset=utf-8", "Cache": "no"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            response.read()
    except Exception as exc:
        log(f"relay failed: {type(exc).__name__}: {str(exc)[:160]}")
        return False
    log(f"published snapshot {public.get('generated_at')}")
    return True


def already_running() -> bool:
    if not LOCK.exists():
        return False
    try:
        pid = int(LOCK.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if pid == os.getpid():
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=5)
    args = parser.parse_args()
    if already_running():
        log("publisher already running; exiting")
        return 0
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(str(os.getpid()), encoding="utf-8")
    try:
        if args.once:
            return 0 if publish_once() else 1
        log("public snapshot publisher started")
        while True:
            try:
                publish_once()
            except Exception as exc:
                log(f"publish loop error: {type(exc).__name__}: {str(exc)[:160]}")
            time.sleep(max(3, args.interval))
    finally:
        if args.once:
            try:
                LOCK.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())

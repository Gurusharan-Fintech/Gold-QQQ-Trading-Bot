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
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
LOG = ROOT / "logs" / "public_snapshot_publisher.log"
LOCK = ROOT / "logs" / "public_snapshot_publisher.lock"
API = "http://127.0.0.1:8765/api"
RELAY = (
    "https://wbapp-m294eapg4a8abwuxxaqrfi.app.workbuddy.cc/ingest"
    "?sharecode=LUMMTXECOB&key=fadfb2505f40086120bd9296c5c9bdff"
)
PUBLIC_KEYS = [
    "account", "daily_pnl", "error", "generated_at", "market_open", "ok",
    "open_orders", "portfolio_history", "positions", "starting_balance",
    "summary", "tracked_positions", "trades", "warnings",
]
MAX_LOG_LINES = 2000
STATE_FILE = ROOT / "config" / "state.json"
LOG_DIR = ROOT / "logs"
RAW_BASE = "https://raw.githubusercontent.com/Gurusharan-Fintech/Gold-QQQ-Trading-Bot/main"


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
        headers={"Content-Type": "application/json; charset=utf-8", "Cache": "no"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            response.read()
    except Exception as exc:
        log(f"relay failed: {type(exc).__name__}: {str(exc)[:160]}")
        return False
    log(f"published snapshot {public.get('generated_at')}")
    return True



def fetch_text(url: str, timeout: int = 15) -> str | None:
    try:
        request = urllib.request.Request(
            f"{url}?t={int(time.time())}",
            headers={"Cache-Control": "no-cache", "User-Agent": "gold-qqq-sync"},
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8")
    except Exception:
        return None


def sync_from_repo() -> None:
    """Mirror state and recent evening logs written by GitHub Actions."""
    text = fetch_text(f"{RAW_BASE}/config/state.json")
    if text:
        try:
            remote = json.loads(text)
        except ValueError:
            remote = None
        if isinstance(remote, dict) and "holdings" in remote:
            try:
                local = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                local = None
            if remote != local:
                STATE_FILE.write_text(json.dumps(remote, indent=2) + "\n", encoding="utf-8")
                log("synced state.json from repository")
    today = datetime.now(ZoneInfo("America/New_York")).date()
    for offset in (0, 1):
        day = today.fromordinal(today.toordinal() - offset).isoformat()
        url = f"{RAW_BASE}/logs/live_evening_{day}.log"
        content = fetch_text(url)
        if not content or not content.strip().startswith("{"):
            continue
        target = LOG_DIR / f"live_evening_{day}.log"
        try:
            if target.exists() and target.read_text(encoding="utf-8") == content:
                continue
        except OSError:
            pass
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        log(f"synced evening log {day} from repository")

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
        counter = 0
        while True:
            try:
                publish_once()
                if counter % 12 == 0:
                    sync_from_repo()
                counter += 1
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

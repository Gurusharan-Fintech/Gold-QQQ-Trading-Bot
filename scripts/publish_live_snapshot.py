"""Publish the local read-only P&L feed to the public dashboard repository.

Reads the local service at 127.0.0.1:8765/api (no credentials are read or
written here) and updates docs/live_data.json in the public staging repo,
then commits and pushes to main. Read-only with respect to the broker.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGE = Path(r"C:\Users\gurus\WorkBuddy AI\2026-11-19-16-05-00\github_repo_staging")
OUT = STAGE / "docs" / "live_data.json"
LOG = ROOT / "logs" / "public_snapshot_publisher.log"
API = "http://127.0.0.1:8765/api"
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
    LOG.write_text("\n".join(lines) + "\n", encoding="utf-8")


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(STAGE), *args],
        capture_output=True,
        text=True,
        timeout=90,
    )


def main() -> int:
    try:
        with urllib.request.urlopen(API, timeout=40) as response:
            payload = json.load(response)
    except Exception as exc:
        log(f"publish failed: {type(exc).__name__}: {str(exc)[:160]}")
        return 1
    if not payload.get("ok"):
        log("publish skipped: local payload ok is false")
        return 1
    public = {key: payload[key] for key in PUBLIC_KEYS if key in payload}
    text = json.dumps(public, indent=2) + "\n"
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    added = git("add", "docs/live_data.json")
    if added.returncode != 0:
        log(f"git add failed: {added.stderr[:160]}")
        return 1
    if git("diff", "--cached", "--quiet").returncode == 0:
        log("published snapshot (no change)")
        return 0
    commit = git("commit", "-m", "Update live snapshot")
    if commit.returncode != 0:
        log(f"git commit failed: {commit.stderr[:160]}")
        return 1
    for attempt in range(2):
        push = git("push", "origin", "main")
        if push.returncode == 0:
            log(f"published snapshot {public.get('generated_at')}")
            return 0
        git("pull", "--rebase", "--autostash", "origin", "main")
    log(f"git push failed: {push.stderr[:160]}")
    return 1


if __name__ == "__main__":
    sys.exit(main())

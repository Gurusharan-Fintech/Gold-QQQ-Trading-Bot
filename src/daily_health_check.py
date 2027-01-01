#!/usr/bin/env python3
"""Read-only daily health guardrail for the SWITCHBACK live bot.

Checks five independent signals of bot health and writes
``reports/health/daily_<America/New_York date>.json``. With ``--send`` it sends
one Telegram alert per New York date and error fingerprint when any check fails.

All broker access is read-only through ``live_bot.client()``. No order, position,
task, or trading rule is ever modified. No secret value is ever printed or logged.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.request import urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import live_bot as lb  # noqa: E402

NY_TZ = ZoneInfo("America/New_York")
STATE = ROOT / "config" / "state.json"
LOGS = ROOT / "logs"
SNAPSHOT = ROOT / "results" / "live_snapshot.json"
INDEX = ROOT / "dashboard" / "index.html"
HEALTH_DIR = ROOT / "reports" / "health"
MARKERS = HEALTH_DIR / "alert_markers.json"
ENDPOINT = "http://127.0.0.1:8765/api"
ENDPOINT_TIMEOUT = 15
ENDPOINT_MAX_AGE = 120
TICK_TASK = "Gold-QQQ-Trading-Bot-Tick"


def parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        ts = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=NY_TZ)
    return ts


def previous_trading_day(day: date) -> date:
    cursor = day - timedelta(days=1)
    while not lb.trading_day(cursor.isoformat()):
        cursor -= timedelta(days=1)
    return cursor


def trading_days_between(start: date, end: date) -> int:
    if end <= start:
        return 0
    cursor = start
    count = 0
    while cursor < end:
        cursor += timedelta(days=1)
        if lb.trading_day(cursor.isoformat()):
            count += 1
    return count


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def check_tick_task() -> dict:
    """Verify the local console task is off and GitHub Actions tick is succeeding."""
    values: dict = {}
    cmd = [
        "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
        "$t = Get-ScheduledTask -TaskName 'Gold-QQQ-Trading-Bot-Tick' -ErrorAction Stop; "
        "$e = if ($null -ne $t.Enabled) { $t.Enabled } else { $t.Settings.Enabled }; "
        "[pscustomobject]@{State=[string]$t.State; Enabled=[bool]$e} | ConvertTo-Json -Compress",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30,
                              encoding="utf-8", errors="replace")
        raw = json.loads(proc.stdout.strip().lstrip("\ufeff")) if proc.returncode == 0 else {}
        if isinstance(raw, list):
            raw = raw[0] if raw else {}
        values["local_task_state"] = raw.get("State", "unknown")
        values["local_task_enabled"] = bool(raw.get("Enabled", False))
    except Exception as exc:
        values["local_task_error"] = type(exc).__name__
    try:
        url = ("https://api.github.com/repos/Gurusharan-Fintech/Gold-QQQ-Trading-Bot/"
               "actions/workflows/live-bot-tick.yml/runs?per_page=1")
        with urlopen(url, timeout=20) as response:
            payload = json.load(response)
        runs = payload.get("workflow_runs") or []
        run = runs[0] if runs else {}
        created = parse_iso(run.get("created_at"))
        age_hours = None
        if created is not None:
            age_hours = (datetime.now(NY_TZ) - created.astimezone(NY_TZ)).total_seconds() / 3600
        values.update({
            "workflow_run_id": run.get("id"),
            "workflow_status": run.get("status"),
            "workflow_conclusion": run.get("conclusion"),
            "workflow_created_at": run.get("created_at"),
            "workflow_age_hours": round(age_hours, 2) if age_hours is not None else None,
        })
        workflow_ok = (
            run.get("status") == "completed"
            and run.get("conclusion") == "success"
            and age_hours is not None and age_hours <= 12
        )
    except Exception as exc:
        values["workflow_error"] = f"{type(exc).__name__}: {str(exc)[:120]}"
        workflow_ok = False
    local_off = values.get("local_task_enabled") is False
    passed = local_off and workflow_ok
    if passed:
        reason = "local tick task disabled and GitHub Actions tick is succeeding"
    elif not local_off:
        reason = "local tick task is enabled and may open a console"
    else:
        reason = "GitHub Actions tick run missing, failed, or stale"
    return {"pass": passed, "reason": reason, "values": values}


def check_evening_run(ny_date: date) -> dict:
    """State marker and successful (aborted=false) evening logs within one trading day."""
    cutoff = previous_trading_day(ny_date)
    try:
        state = load_json(STATE)
    except Exception as exc:
        return {
            "pass": False,
            "reason": "cannot read state.json",
            "values": {"error": type(exc).__name__},
        }
    state_date = state.get("last_evening_run_date")
    successful_logs = []
    for path in sorted(LOGS.glob("live_evening_*.log")):
        try:
            payload = load_json(path)
        except Exception:
            continue
        if payload.get("aborted") is False:
            as_of = payload.get("as_of")
            if isinstance(as_of, str):
                successful_logs.append({"file": path.name, "date": as_of, "mode": payload.get("mode")})
    latest_log = max(successful_logs, key=lambda row: row["date"]) if successful_logs else None
    latest_log_date = latest_log["date"] if latest_log else None

    def fresh(day_str: object) -> bool:
        try:
            day = date.fromisoformat(str(day_str))
        except (TypeError, ValueError):
            return False
        return cutoff <= day <= ny_date

    state_fresh = fresh(state_date)
    log_fresh = fresh(latest_log_date)
    passed = state_fresh and log_fresh
    return {
        "pass": passed,
        "reason": (
            "last successful evening run within one trading day"
            if passed
            else f"last successful evening run is stale (cutoff {cutoff.isoformat()})"
        ),
        "values": {
            "state_last_evening_run_date": state_date,
            "latest_successful_log_date": latest_log_date,
            "latest_successful_log": latest_log["file"] if latest_log else None,
            "cutoff_date": cutoff.isoformat(),
            "state_fresh": state_fresh,
            "log_fresh": log_fresh,
        },
    }


def check_pnl_endpoint(now: datetime) -> dict:
    """Real HTTP GET, not a TCP port probe; requires ok=true and fresh generated_at."""
    try:
        with urlopen(ENDPOINT, timeout=ENDPOINT_TIMEOUT) as response:
            payload = json.load(response)
        ok_flag = payload.get("ok") is True
        generated_at = payload.get("generated_at")
        ts = parse_iso(generated_at)
        age = abs((now - ts).total_seconds()) if ts is not None else None
        passed = bool(ok_flag and age is not None and age <= ENDPOINT_MAX_AGE)
        return {
            "pass": passed,
            "reason": (
                f"P&L endpoint fresh ({age:.1f}s old)"
                if passed
                else "P&L endpoint unavailable or stale"
            ),
            "values": {
                "ok": ok_flag,
                "generated_at": generated_at,
                "age_seconds": round(age, 1) if age is not None else None,
                "max_age_seconds": ENDPOINT_MAX_AGE,
            },
        }
    except Exception as exc:
        return {
            "pass": False,
            "reason": "P&L endpoint unavailable or stale",
            "values": {"ok": False, "error": type(exc).__name__, "max_age_seconds": ENDPOINT_MAX_AGE},
        }


def check_state_vs_broker() -> dict:
    """Read-only comparison of config/state.json holdings against broker positions."""
    try:
        state = load_json(STATE)
    except Exception as exc:
        return {
            "pass": False,
            "reason": "cannot read state.json",
            "values": {"error": type(exc).__name__},
        }
    holdings = state.get("holdings", {})
    state_positions = {
        str(symbol): int(item.get("qty", 0))
        for symbol, item in holdings.items()
        if isinstance(item, dict) and int(item.get("qty", 0)) > 0
    }
    try:
        positions = lb.client().get_all_positions()
        broker_positions = {
            str(pos.symbol): int(float(pos.qty))
            for pos in positions
            if int(float(pos.qty)) > 0
        }
    except Exception as exc:
        return {
            "pass": False,
            "reason": "broker position query failed",
            "values": {"state_positions": state_positions, "error": type(exc).__name__},
        }
    mismatches = sorted(
        symbol
        for symbol in set(state_positions) | set(broker_positions)
        if state_positions.get(symbol, 0) != broker_positions.get(symbol, 0)
    )
    passed = not mismatches
    return {
        "pass": passed,
        "reason": (
            "state holdings match broker positions"
            if passed
            else f"state versus broker mismatch: {', '.join(mismatches)}"
        ),
        "values": {
            "state_positions": state_positions,
            "broker_positions": broker_positions,
            "mismatches": mismatches,
        },
    }


def check_dashboard_snapshot(ny_date: date) -> dict:
    """Snapshot generated_at is within one trading day and embedded in index.html."""
    cutoff = previous_trading_day(ny_date)
    try:
        snapshot = load_json(SNAPSHOT)
        index_text = INDEX.read_text(encoding="utf-8")
    except Exception as exc:
        return {
            "pass": False,
            "reason": "cannot read snapshot or dashboard index",
            "values": {"error": type(exc).__name__},
        }
    generated_at = snapshot.get("generated_at")
    ts = parse_iso(generated_at)
    snap_ny_date = ts.astimezone(NY_TZ).date() if ts is not None else None
    contained = bool(generated_at and generated_at in index_text)
    fresh = bool(snap_ny_date and cutoff <= snap_ny_date <= ny_date)
    passed = fresh and contained
    return {
        "pass": passed,
        "reason": (
            "dashboard snapshot fresh and embedded in index.html"
            if passed
            else f"dashboard snapshot stale or missing from index.html (cutoff {cutoff.isoformat()})"
        ),
        "values": {
            "snapshot_generated_at": generated_at,
            "snapshot_ny_date": snap_ny_date.isoformat() if snap_ny_date else None,
            "cutoff_date": cutoff.isoformat(),
            "trading_days_stale": trading_days_between(snap_ny_date, ny_date) if snap_ny_date else None,
            "index_contains_generated_at": contained,
        },
    }


def error_fingerprint(ny_date: date, checks: dict) -> str:
    """Stable fingerprint of the failing condition, excluding volatile timestamps."""
    failed = sorted(name for name, item in checks.items() if not item["pass"])
    parts = [ny_date.isoformat(), *failed]
    for name in failed:
        values = checks[name].get("values", {})
        if name == "tick_task":
            parts.append(f"{values.get('enabled')}/{values.get('state')}/{values.get('error', '')}")
        elif name == "evening_run":
            parts.append(f"{values.get('state_last_evening_run_date')}/{values.get('latest_successful_log_date')}")
        elif name == "pnl_endpoint":
            parts.append(f"{values.get('ok')}/{values.get('error', '')}")
        elif name == "state_vs_broker":
            parts.append(f"{','.join(values.get('mismatches', []))}/{values.get('error', '')}")
        elif name == "dashboard_snapshot":
            parts.append(f"{values.get('snapshot_ny_date')}/{values.get('index_contains_generated_at')}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def load_markers() -> dict:
    if MARKERS.exists():
        try:
            return load_json(MARKERS)
        except Exception:
            return {"sent": {}}
    return {"sent": {}}


def write_markers(markers: dict) -> None:
    HEALTH_DIR.mkdir(parents=True, exist_ok=True)
    MARKERS.write_text(json.dumps(markers, indent=2) + "\n", encoding="utf-8")


def alert_message(ny_date: date, checks: dict, report_path: Path) -> str:
    lines = ["BOT HEALTH CRITICAL", f"Date: {ny_date.isoformat()}"]
    for name, item in checks.items():
        if not item["pass"]:
            lines.append(f"- {name}: {item['reason']}")
    lines.append(f"Report: {report_path.relative_to(ROOT).as_posix()}")
    return "\n".join(lines)


def maybe_send_alert(ny_date: date, checks: dict, now_iso: str, report_path: Path) -> dict:
    failed = sorted(name for name, item in checks.items() if not item["pass"])
    if not failed:
        return {"attempted": False, "sent": False, "reason": "all checks passed"}
    fingerprint = error_fingerprint(ny_date, checks)
    key = f"{ny_date.isoformat()}:{fingerprint}"
    markers = load_markers()
    sent_markers = markers.setdefault("sent", {})
    if key in sent_markers:
        return {
            "attempted": False,
            "sent": False,
            "reason": "already sent for this date and error fingerprint",
            "fingerprint": fingerprint,
        }
    delivered = lb.telegram_alert(alert_message(ny_date, checks, report_path))
    sent = bool(delivered.get("sent"))
    result = {
        "attempted": True,
        "sent": sent,
        "configured": bool(delivered.get("configured")),
        "fingerprint": fingerprint,
        "failed_checks": failed,
    }
    if sent:
        sent_markers[key] = {
            "date": ny_date.isoformat(),
            "fingerprint": fingerprint,
            "sent_at": now_iso,
            "failed_checks": failed,
            "report": report_path.relative_to(ROOT).as_posix(),
        }
        write_markers(markers)
    else:
        result["reason"] = "telegram delivery did not succeed: " + str(
            delivered.get("error") or "not configured"
        )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only daily health check for the SWITCHBACK bot.")
    parser.add_argument("--dry-run", action="store_true", help="Write the health report without sending Telegram alerts.")
    parser.add_argument("--send", action="store_true", help="Send one Telegram alert on failure (ignored with --dry-run).")
    args = parser.parse_args()

    ny_now = datetime.now(NY_TZ)
    ny_date = ny_now.date()
    now_iso = ny_now.isoformat()
    checks = {
        "tick_task": check_tick_task(),
        "evening_run": check_evening_run(ny_date),
        "pnl_endpoint": check_pnl_endpoint(ny_now),
        "state_vs_broker": check_state_vs_broker(),
        "dashboard_snapshot": check_dashboard_snapshot(ny_date),
    }
    failed = sorted(name for name, item in checks.items() if not item["pass"])
    overall_pass = not failed
    HEALTH_DIR.mkdir(parents=True, exist_ok=True)
    report_path = HEALTH_DIR / f"daily_{ny_date.isoformat()}.json"
    if args.dry_run:
        alert = {"attempted": False, "sent": False, "reason": "dry-run"}
    elif args.send:
        alert = maybe_send_alert(ny_date, checks, now_iso, report_path)
    else:
        alert = {"attempted": False, "sent": False, "reason": "send not requested"}

    report = {
        "date": ny_date.isoformat(),
        "generated_at": now_iso,
        "overall": "PASS" if overall_pass else "FAIL",
        "pass": overall_pass,
        "failed_checks": failed,
        "checks": checks,
        "alert": alert,
    }
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    print(f"Daily health check {ny_date.isoformat()}: {report['overall']} ({report_path.relative_to(ROOT).as_posix()})")
    for name, item in checks.items():
        print(f"  {name}: {'PASS' if item['pass'] else 'FAIL'} - {item['reason']}")
    print(f"  alert: attempted={alert['attempted']} sent={alert['sent']} reason={alert.get('reason', 'telegram alert sent')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

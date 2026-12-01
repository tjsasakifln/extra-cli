#!/usr/bin/env python3
"""Health check for Extra Consultoria VPS — DB, Storage Box, Disk, System.

Extra Consultoria — Story FEAT-4.1
Runs via systemd timer (extra-health-check) every 30 minutes.
Logs structured JSON to journald.

Exit codes:
    0 — All checks passed
    1 — Warnings only (disk > 80%)
    2 — Critical failure (DB unreachable, Storage Box unmounted)
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from config.logging_config import get_logger, set_correlation_id

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Canonical path: systemd EnvironmentFile=/opt/extra-consultoria/.env supplies DSN.
# Never silently use a passwordless default that fails auth and confuses operators.
DB_DSN = (os.getenv("LOCAL_DATALAKE_DSN") or os.getenv("DATABASE_URL") or "").strip()
STORAGE_BOX_MOUNT = os.getenv("BACKUP_MOUNT_POINT", "/mnt/storage-box")
# Off-site mount is optional until configured; set REQUIRE_STORAGE_BOX=1 to enforce.
REQUIRE_STORAGE_BOX = os.getenv("REQUIRE_STORAGE_BOX", "0").lower() in {
    "1",
    "true",
    "yes",
}
DISK_WARN_PCT = 80
DISK_CRIT_PCT = 90


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def check_db() -> tuple[bool, str]:
    """Check PostgreSQL connectivity via psql."""
    if not DB_DSN:
        return (
            False,
            "LOCAL_DATALAKE_DSN/DATABASE_URL unset — load EnvironmentFile or export DSN "
            "(systemd unit must include EnvironmentFile=/opt/extra-consultoria/.env)",
        )
    try:
        result = subprocess.run(  # noqa: S603 — shell=False default
            ["psql", DB_DSN, "-c", "SELECT 1 AS ok", "-t", "-A"],  # noqa: S607 — psql resolved from PATH in production VPS
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0 and "1" in result.stdout.strip():
            return True, "PostgreSQL OK"
        return False, f"psql error: {result.stderr.strip()}"
    except subprocess.TimeoutExpired:
        return False, "psql timeout (10s)"
    except FileNotFoundError:
        return False, "psql not found"
    except Exception as e:
        return False, str(e)


def check_storage_box() -> tuple[bool, str]:
    """Check if Storage Box / off-site backup mount is mounted and accessible.

    When REQUIRE_STORAGE_BOX is unset/false, a missing mount is a soft skip
    (not critical) so health stays green on hosts with local-only backup until
    off-site is provisioned. Operational off-site proof is a separate gate.
    """
    if not os.path.ismount(STORAGE_BOX_MOUNT):
        msg = f"Storage Box not mounted at {STORAGE_BOX_MOUNT}"
        if REQUIRE_STORAGE_BOX:
            return False, msg
        return True, f"SKIP (optional): {msg}"
    try:
        entries = os.listdir(STORAGE_BOX_MOUNT)
        return True, f"Storage Box OK ({len(entries)} entries)"
    except PermissionError:
        return False, "Storage Box mounted but permission denied"
    except Exception as e:
        return False, str(e)


def check_disk() -> tuple[int, str]:
    """Check disk usage. Returns (severity, message)."""
    usage = shutil.disk_usage("/")
    pct = usage.used / usage.total * 100
    total_gb = usage.total / (1024**3)
    used_gb = usage.used / (1024**3)
    free_gb = usage.free / (1024**3)
    msg = f"Disk: {used_gb:.1f}G / {total_gb:.1f}G ({pct:.0f}%) — {free_gb:.1f}G free"
    if pct >= DISK_CRIT_PCT:
        return 2, msg
    if pct >= DISK_WARN_PCT:
        return 1, msg
    return 0, msg


def check_system() -> tuple[bool, str]:
    """Basic system checks: memory, load."""
    try:
        load = os.getloadavg()
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                parts = line.split(":")
                if len(parts) == 2:
                    mem[parts[0].strip()] = parts[1].strip()
        mem_total = int(mem.get("MemTotal", "0").split()[0]) // 1024
        mem_avail = int(mem.get("MemAvailable", "0").split()[0]) // 1024
        mem_pct = (1 - mem_avail / mem_total) * 100 if mem_total > 0 else 0
        return (
            True,
            f"Load: {load[0]:.1f} {load[1]:.1f} {load[2]:.1f} | Mem: {mem_pct:.0f}% used ({mem_avail}M avail / {mem_total}M total)",
        )
    except Exception as e:
        return False, str(e)


CRITICAL_TIMERS = (
    "pncp-contracts.timer",
    "extra-confenge-target-fit-refresh.timer",
    "extra-confenge-target-fit-reconcile.timer",
    "extra-crawl-pncp.timer",
    "extra-crawl-ciga-ckan.timer",
    "extra-health-check.timer",
    "extra-contracts-soak.timer",
)

CRITICAL_SERVICES = (
    "extra-confenge-target-fit-worker.service",
)

CRITICAL_UNIT_TOKENS = (
    "pncp-contracts",
    "extra-crawl-pncp",
    "extra-crawl-ciga",
    "extra-health",
    "extra-contracts-soak",
    "extra-weekly",
)


# Durable ledgers written by the OnFailure recorder and by check-alerts. A
# delivery failure in either one means alerts only reach this host's disk.
ALERT_DELIVERY_LEDGERS = (
    Path(os.getenv("ALERT_ONFAILURE_LEDGER", "/var/lib/extra-consultoria/alerts/onfailure.jsonl")),
    Path(os.getenv("ALERT_LEDGER_PATH", "/var/lib/extra-consultoria/alerts/alert_ledger.jsonl")),
)
ALERT_DELIVERY_WINDOW_HOURS = float(os.getenv("ALERT_DELIVERY_WINDOW_HOURS", "24"))
_DELIVERY_FAILURE_EVENTS = frozenset({"delivery_failed", "webhook_failure"})
_LEDGER_TAIL_BYTES = 2 * 1024 * 1024


def _parse_ledger_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _ledger_tail(path: Path) -> list[dict]:
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        handle.seek(max(0, size - _LEDGER_TAIL_BYTES))
        raw = handle.read().decode("utf-8", errors="replace")
    events: list[dict] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            events.append(item)
    return events


def check_alert_delivery(
    ledgers: tuple[Path, ...] = ALERT_DELIVERY_LEDGERS,
    *,
    now: datetime | None = None,
    window_hours: float = ALERT_DELIVERY_WINDOW_HOURS,
) -> tuple[bool, str]:
    """Fail when alert delivery itself failed within the window.

    Successful deliveries are not ledgered, so the signal is the presence of
    recent delivery failures. Without this check a dead webhook stays silent:
    every OnFailure and check-alerts event lands only in local JSONL files.
    """
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(hours=window_hours)
    failures: list[tuple[datetime, str]] = []
    unreadable: list[str] = []
    for ledger in ledgers:
        if not ledger.is_file():
            continue
        try:
            events = _ledger_tail(ledger)
        except OSError as exc:
            unreadable.append(f"{ledger.name}: {exc.__class__.__name__}")
            continue
        for event in events:
            if event.get("event") not in _DELIVERY_FAILURE_EVENTS:
                continue
            at = _parse_ledger_time(event.get("at"))
            if at is None or at < cutoff:
                continue
            reason = str(event.get("reason") or event.get("message") or "unknown")
            failures.append((at, reason.splitlines()[0][:80]))
    if unreadable:
        return False, "alert delivery ledgers unreadable: " + ", ".join(unreadable)
    if not failures:
        return True, f"no alert delivery failures in last {window_hours:g}h"
    last_at, last_reason = max(failures)
    return False, (
        f"alert delivery failing: {len(failures)} failed deliveries in last {window_hours:g}h "
        f"(last {last_at.isoformat()}: {last_reason}); alerts only reach the host ledgers. "
        "ACTION: point NOTIFY_WEBHOOK_URL (or WEBHOOK_URL) in /opt/extra-consultoria/.env at a "
        "working channel and verify with scripts/check-alerts.py --test"
    )


def check_failed_units() -> tuple[bool, str]:
    """Fail when critical systemd units are in failed state."""
    try:
        r = subprocess.run(  # noqa: S603
            ["systemctl", "--failed", "--plain", "--no-legend"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=15,
        )
        lines = [ln for ln in (r.stdout or "").splitlines() if ln.strip()]
        critical = [ln for ln in lines if any(tok in ln for tok in CRITICAL_UNIT_TOKENS)]
        if critical:
            return False, f"critical failed units: {len(critical)} ({critical[0][:80]})"
        return True, f"no critical failed units (total_failed={len(lines)})"
    except Exception as e:
        return False, f"failed_units check error: {e}"


def check_critical_timers() -> tuple[bool, str]:
    """Require critical timers enabled + active."""
    bad: list[str] = []
    for unit in CRITICAL_TIMERS:
        try:
            en = subprocess.run(  # noqa: S603
                ["systemctl", "is-enabled", unit],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=10,
            )
            ac = subprocess.run(  # noqa: S603
                ["systemctl", "is-active", unit],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=10,
            )
            en_s = (en.stdout or "").strip()
            ac_s = (ac.stdout or "").strip()
            if en_s not in {"enabled", "static"} or ac_s != "active":
                bad.append(f"{unit}:enabled={en_s}:active={ac_s}")
        except Exception as e:
            bad.append(f"{unit}:err={e}")
    if bad:
        return False, "; ".join(bad[:5])
    return True, f"critical timers OK ({len(CRITICAL_TIMERS)})"


def check_critical_services() -> tuple[bool, str]:
    """Require long-running maintenance workers enabled + active."""
    bad: list[str] = []
    for unit in CRITICAL_SERVICES:
        try:
            en = subprocess.run(  # noqa: S603
                ["systemctl", "is-enabled", unit],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=10,
            )
            ac = subprocess.run(  # noqa: S603
                ["systemctl", "is-active", unit],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=10,
            )
            en_s = (en.stdout or "").strip()
            ac_s = (ac.stdout or "").strip()
            if en_s != "enabled" or ac_s != "active":
                bad.append(f"{unit}:enabled={en_s}:active={ac_s}")
        except Exception as exc:  # noqa: BLE001 - health reports every unit
            bad.append(f"{unit}:err={type(exc).__name__}:{exc}")
    if bad:
        return False, "; ".join(bad)
    return True, f"critical services OK ({len(CRITICAL_SERVICES)})"


def validate_dual_coverage_summary(data: dict) -> tuple[bool, str]:
    """Validate gate plus explicit denominator, zero-count and as_of contract."""
    if data.get("dual_gate_status") != "PASS":
        return False, f"dual_gate_status={data.get('dual_gate_status')}"
    if not data.get("pipeline_success") or not data.get("scope_complete"):
        return False, "dual pipeline/scope not complete"
    if not data.get("as_of"):
        return False, "dual summary missing as_of"
    caps = data.get("capabilities") or {}
    for name in ("open_tenders", "historical_contracts"):
        c = caps.get(name) or {}
        required = (
            "as_of",
            "applicable_denominator",
            "covered_numerator",
            "success_zero_count",
        )
        missing = [field for field in required if c.get(field) is None]
        if missing:
            return False, f"{name}: missing explicit {','.join(missing)}"
        try:
            denominator = int(c["applicable_denominator"])
            numerator = int(c["covered_numerator"])
            zero_count = int(c["success_zero_count"])
        except (TypeError, ValueError):
            return False, f"{name}: invalid denominator/numerator/zero counts"
        if denominator <= 0 or numerator < 0 or numerator > denominator:
            return False, f"{name}: invalid coverage fraction {numerator}/{denominator}"
        if zero_count < 0 or zero_count > numerator:
            return False, f"{name}: invalid success_zero_count={zero_count}"
        pct = c.get("coverage_pct")
        try:
            f = float(pct)
        except (TypeError, ValueError):
            return False, f"{name}: missing coverage_pct"
        if f > 1.0:
            f = f / 100.0
        if f < 0.95:
            return False, f"{name}: coverage={f:.4f} < 0.95"
    return True, "dual PASS with explicit denominator/as_of"


def _artifact_roots(cwd: Path | None = None) -> list[Path]:
    """Writable working directory first, then the code tree.

    Under an immutable release the code lives in a read-only tree while
    ``output/`` is written under the unit's WorkingDirectory
    (/opt/extra-consultoria); looking only next to the code reported a present
    artifact as missing.
    """
    roots = [(cwd or Path.cwd()).resolve(), Path(__file__).resolve().parents[1]]
    return list(dict.fromkeys(roots))


def check_dual_coverage_artifact(roots: list[Path] | None = None) -> tuple[bool, str]:
    """Require dual coverage artifact PASS with both capabilities >=95%."""
    candidates = [
        "output/coverage/dual-campaign-orrc-01/dual-capability-coverage-summary.json",
        "output/coverage/dual-latest/dual-capability-coverage-summary.json",
        "output/coverage/dual-capability-coverage-summary.json",
    ]
    paths = [root / rel for root in (roots or _artifact_roots()) for rel in candidates]
    for path in paths:
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            return False, f"dual summary unreadable: {e}"
        ok, message = validate_dual_coverage_summary(data)
        return ok, f"{message}; artifact={path.name}" if ok else message
    return False, "dual coverage summary missing"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    timestamp = datetime.now(UTC).isoformat()
    set_correlation_id()  # set correlation_id for structured logging
    exit_code = 0
    results: dict[str, dict] = {}

    logger.info(
        "Health check started",
        extra={"extra_data": {"host": os.uname().nodename}},
    )

    # Run checks
    db_ok, db_msg = check_db()
    results["db"] = {"status": "pass" if db_ok else "fail", "message": db_msg}
    if not db_ok:
        exit_code = 2

    sb_ok, sb_msg = check_storage_box()
    results["storage_box"] = {"status": "pass" if sb_ok else "fail", "message": sb_msg}
    if not sb_ok:
        # Critical only when off-site mount is required by env.
        exit_code = 2 if REQUIRE_STORAGE_BOX else max(exit_code, 1)

    disk_severity, disk_msg = check_disk()
    disk_status = "pass" if disk_severity == 0 else ("warn" if disk_severity == 1 else "fail")
    results["disk"] = {"status": disk_status, "message": disk_msg}
    if disk_severity == 2:
        exit_code = 2
    elif disk_severity == 1 and exit_code == 0:
        exit_code = 1

    sys_ok, sys_msg = check_system()
    results["system"] = {"status": "pass" if sys_ok else "fail", "message": sys_msg}

    fu_ok, fu_msg = check_failed_units()
    results["failed_units"] = {"status": "pass" if fu_ok else "fail", "message": fu_msg}
    if not fu_ok:
        exit_code = 2

    ad_ok, ad_msg = check_alert_delivery()
    results["alert_delivery"] = {"status": "pass" if ad_ok else "fail", "message": ad_msg}
    if not ad_ok:
        exit_code = 2

    tm_ok, tm_msg = check_critical_timers()
    results["critical_timers"] = {"status": "pass" if tm_ok else "fail", "message": tm_msg}
    if not tm_ok:
        exit_code = 2

    svc_ok, svc_msg = check_critical_services()
    results["critical_services"] = {
        "status": "pass" if svc_ok else "fail",
        "message": svc_msg,
    }
    if not svc_ok:
        exit_code = 2

    dual_ok, dual_msg = check_dual_coverage_artifact()
    results["dual_coverage"] = {
        "status": "pass" if dual_ok else "fail",
        "message": dual_msg,
    }
    if not dual_ok:
        # Soft-fail when dual artifact is stale/missing so DB-only hosts still boot;
        # production VPS with dual PASS keeps hard green.
        exit_code = max(exit_code, 1)

    # Build structured log for journald
    report = {
        "event": "health_check",
        "timestamp": timestamp,
        "host": os.uname().nodename,
        "exit_code": exit_code,
        "results": results,
    }
    print(json.dumps(report))

    # Also log via structured logger (includes correlation_id)
    log_level = logging.ERROR if exit_code == 2 else (logging.WARNING if exit_code == 1 else logging.INFO)
    logger.log(
        log_level,
        "Health check completed: exit_code=%d",
        exit_code,
        extra={"extra_data": {"report": report}},
    )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())

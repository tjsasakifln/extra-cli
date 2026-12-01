"""Storage-guard alert and alert-delivery health check.

Evidence (ec-prod): between 23 and 25/11/2026 ``pncp-contracts`` refused every
batch with ``available=51627741184 required=53688404161 low_free=53687091200``
while the percentage disk check (crit 90%) only reached warning, and every
webhook delivery had been failing with HTTP 404 since 2026-08-24, so no alert
left the host.
"""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from scripts.health_check import check_alert_delivery

LOW_FREE = 53_687_091_200
GUARD_ENV = {
    "STORAGE_RETENTION_APPLY": "1",
    "STORAGE_RETENTION_SPACE_PATH": "/var/lib/postgresql",
    "STORAGE_RETENTION_LOW_FREE_BYTES": str(LOW_FREE),
}


def _load_check_alerts():
    path = Path(__file__).resolve().parents[1] / "scripts" / "check-alerts.py"
    spec = importlib.util.spec_from_file_location("check_alerts_visibility", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_storage_guard_alert_is_critical_when_collector_would_refuse() -> None:
    alerts = _load_check_alerts()
    registry = alerts.AlertRegistry()
    alerts.check_contracts_storage_guard(registry, env=GUARD_ENV, free_bytes=51_627_741_184)

    assert registry.has_critical()
    (alert,) = registry.alerts
    assert alert["category"] == "storage_guard"
    assert "saida 73" in alert["message"]
    assert "source_stale" in alert["message"]
    assert "Acao: liberar ao menos 1.9 GiB" in alert["message"]
    details = json.loads(alert["details"])
    assert details["shortfall_bytes"] == LOW_FREE - 51_627_741_184


def test_storage_guard_warns_before_blocking_and_is_silent_with_headroom() -> None:
    alerts = _load_check_alerts()
    near = alerts.AlertRegistry()
    alerts.check_contracts_storage_guard(near, env=GUARD_ENV, free_bytes=int(LOW_FREE * 1.05))
    assert near.has_warnings() and not near.has_critical()

    healthy = alerts.AlertRegistry()
    alerts.check_contracts_storage_guard(healthy, env=GUARD_ENV, free_bytes=111_600_652_288)
    assert healthy.alerts == []


def test_storage_guard_alert_follows_collector_configuration() -> None:
    alerts = _load_check_alerts()
    disabled = alerts.AlertRegistry()
    alerts.check_contracts_storage_guard(
        disabled, env={**GUARD_ENV, "STORAGE_RETENTION_APPLY": "0"}, free_bytes=1
    )
    assert disabled.alerts == []

    misconfigured = alerts.AlertRegistry()
    alerts.check_contracts_storage_guard(
        misconfigured, env={**GUARD_ENV, "STORAGE_RETENTION_LOW_FREE_BYTES": "abc"}, free_bytes=1
    )
    assert misconfigured.has_warnings()


def _write_ledger(path: Path, events: list[dict]) -> Path:
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    return path


def _at(now: datetime, hours: float) -> str:
    return (now - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def test_alert_delivery_fails_on_recent_webhook_failures(tmp_path: Path) -> None:
    now = datetime(2026, 11, 30, 23, 30, tzinfo=UTC)
    onfailure = _write_ledger(
        tmp_path / "onfailure.jsonl",
        [
            {"at": _at(now, 1), "event": "service_failed", "service": "extra-weekly.service"},
            {"at": _at(now, 1), "event": "delivery_failed", "channel": "webhook", "reason": "HTTP 404"},
        ],
    )
    pipeline = _write_ledger(
        tmp_path / "alert_ledger.jsonl",
        [{"at": _at(now, 0.25), "event": "webhook_failure", "message": "HTTP 404: Not Found"}],
    )

    ok, message = check_alert_delivery((onfailure, pipeline), now=now, window_hours=24)

    assert not ok
    assert "2 failed deliveries" in message
    assert "HTTP 404: Not Found" in message
    assert "NOTIFY_WEBHOOK_URL" in message


def test_alert_delivery_passes_when_failures_are_old_or_absent(tmp_path: Path) -> None:
    now = datetime(2026, 11, 30, 23, 30, tzinfo=UTC)
    old = _write_ledger(
        tmp_path / "onfailure.jsonl",
        [
            {"at": _at(now, 30), "event": "delivery_failed", "reason": "HTTP 404"},
            {"at": _at(now, 1), "event": "service_failed"},
            "not json",  # type: ignore[list-item]
        ],
    )
    ok, message = check_alert_delivery((old, tmp_path / "missing.jsonl"), now=now, window_hours=24)
    assert ok, message


def test_dual_coverage_artifact_is_found_in_working_directory(tmp_path: Path) -> None:
    from scripts.health_check import _artifact_roots, check_dual_coverage_artifact

    release = tmp_path / "release"
    workdir = tmp_path / "workdir"
    summary = workdir / "output" / "coverage" / "dual-latest" / "dual-capability-coverage-summary.json"
    summary.parent.mkdir(parents=True)
    summary.write_text("{}", encoding="utf-8")

    ok, message = check_dual_coverage_artifact([release, workdir])
    assert message != "dual coverage summary missing"
    assert check_dual_coverage_artifact([release]) == (False, "dual coverage summary missing")
    assert _artifact_roots(workdir)[0] == workdir.resolve()

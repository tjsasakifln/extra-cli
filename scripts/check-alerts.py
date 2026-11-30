#!/usr/bin/env python3
"""Periodic alert checker — verifica condicoes criticas e dispara notificacoes.

Extra Consultoria — Story TD-5.5
Verificacoes:
    - Falha consecutiva de crawler (padrao: 3x)
    - Disco cheio (>90%)
    - DB offline
    - Storage Box inacessivel
    - Backup falhou
    - API keys expiradas ou proximas do vencimento

Integra com:
    - ``health_check.py`` para checagens de infraestrutura
    - ``collect-metrics.py`` para metricas de crawl
    - ``notify.py`` para disparo de notificacoes

Usage:
    python scripts/check-alerts.py                          # Run all checks
    python scripts/check-alerts.py --json                   # JSON output
    python scripts/check-alerts.py --dry-run                # Don't send notifications
    python scripts/check-alerts.py --test                   # Test alert (always sends)

Exit codes:
    0 — All checks passed (no alerts triggered)
    1 — Warnings only (e.g. disk > 80%)
    2 — Critical alerts triggered
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from config.logging_config import get_logger, set_correlation_id
from config.settings import DEFAULT_DSN

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Configuration from environment
# ---------------------------------------------------------------------------

ALERT_CONSECUTIVE_FAILURES = int(os.getenv("ALERT_CONSECUTIVE_FAILURES", "3"))
ALERT_DISK_CRIT_PCT = int(os.getenv("ALERT_DISK_CRIT_PCT", "90"))
ALERT_DISK_WARN_PCT = int(os.getenv("ALERT_DISK_WARN_PCT", "80"))
ALERT_BACKUP_MAX_HOURS = int(os.getenv("ALERT_BACKUP_MAX_HOURS", "28"))

BACKUP_LOG_FILE = os.getenv("BACKUP_LOG_FILE", "/var/log/backup-database.log")
LOCAL_BACKUP_DIR = os.getenv("LOCAL_BACKUP_DIR", "/var/lib/extra-consultoria/backups/postgresql")
STORAGE_BOX_MOUNT = os.getenv("BACKUP_MOUNT_POINT", "/mnt/storage-box")
# Align with health_check: off-site mount optional until provisioned.
REQUIRE_STORAGE_BOX = os.getenv("REQUIRE_STORAGE_BOX", "0").lower() in {
    "1",
    "true",
    "yes",
}
# Scope for campaign ops hosts that only run contracts path initially.
ALERT_SCOPE = os.getenv("ALERT_SCOPE", "all").strip().lower()

# API keys that should be checked (name, purpose)
REQUIRED_API_KEYS: list[tuple[str, str]] = [
    ("OPENAI_API_KEY", "OpenAI LLM"),
    ("DOM_SC_API_KEY", "DOM-SC"),
    # PORTAL_TRANSPARENCIA_API_KEY is optional — skip if absent
]
# Keys required only for non-contracts scopes
_NON_CONTRACTS_KEYS = {"OPENAI_API_KEY", "DOM_SC_API_KEY"}


# ---------------------------------------------------------------------------
# Alert state
# ---------------------------------------------------------------------------


class AlertRegistry:
    """Collects triggered alerts and decides severity."""

    def __init__(self) -> None:
        self.alerts: list[dict[str, Any]] = []
        self.delivery_results: list[dict[str, Any]] = []
        self.max_severity = 0

    def add(
        self,
        severity: int,
        category: str,
        title: str,
        message: str,
        details: str = "",
    ) -> None:
        """Register an alert.

        Args:
            severity: 0=info, 1=warning, 2=critical.
            category: Alert category (crawl, disk, db, storage, backup, api_key).
            title: Short alert title.
            message: Human-readable alert message.
            details: Optional technical details.
        """
        self.alerts.append(
            {
                "severity": severity,
                "category": category,
                "title": title,
                "message": message,
                "details": details,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )
        self.max_severity = max(self.max_severity, severity)

    def has_critical(self) -> bool:
        return any(a["severity"] >= 2 for a in self.alerts)

    def has_warnings(self) -> bool:
        return any(a["severity"] == 1 for a in self.alerts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": "alert_check",
            "timestamp": datetime.now(UTC).isoformat(),
            "host": os.uname().nodename,
            "total_alerts": len(self.alerts),
            "max_severity": self.max_severity,
            "alerts": self.alerts,
            "delivery_results": self.delivery_results,
        }


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def check_consecutive_crawl_failures(registry: AlertRegistry, threshold: int) -> None:
    """Check for sources with N consecutive failures in ingestion_runs."""
    logger.debug("Checking consecutive crawl failures (threshold=%d)", threshold)
    try:
        import psycopg2  # noqa: PLC0415

        conn = psycopg2.connect(DEFAULT_DSN)
        cur = conn.cursor()
        cur.execute(
            """WITH ranked AS (
                SELECT source, status, started_at,
                    ROW_NUMBER() OVER (PARTITION BY source ORDER BY started_at DESC) AS rn
                FROM ingestion_runs
                WHERE started_at >= NOW() - INTERVAL '48 hours'
            ),
            consec AS (
                SELECT source, COUNT(*) AS cnt,
                    MAX(started_at) AS last_fail,
                    STRING_AGG(started_at::text, ', ' ORDER BY started_at DESC) AS fail_times
                FROM ranked
                WHERE rn <= %s AND status = 'failed'
                GROUP BY source
                HAVING COUNT(*) >= %s
            )
            SELECT source, cnt, last_fail, fail_times FROM consec
            ORDER BY cnt DESC""",
            (threshold + 3, threshold),
        )
        for row in cur.fetchall():
            registry.add(
                severity=2,
                category="crawl",
                title=f"Crawler {row[0]}: {row[1]} falhas consecutivas",
                message=(
                    f"O crawler '{row[0]}' falhou {row[1]} vezes consecutivas. "
                    f"Ultima falha: {row[2].isoformat() if row[2] else 'N/A'}."
                ),
                details=f"Falhas: {row[3]}" if row[3] else "",
            )
        cur.close()
        conn.close()
    except Exception as e:
        logger.warning("Cannot check consecutive failures (DB may be offline): %s", e)


def check_disk(registry: AlertRegistry) -> None:
    """Check disk usage against warning and critical thresholds."""
    logger.debug("Checking disk space")
    try:
        usage = shutil.disk_usage("/")
        pct = usage.used / usage.total * 100
        total_gb = usage.total / (1024**3)
        free_gb = usage.free / (1024**3)

        if pct >= ALERT_DISK_CRIT_PCT:
            registry.add(
                severity=2,
                category="disk",
                title=f"Disco critico: {pct:.0f}% utilizado",
                message=(
                    f"Disco em / esta com {pct:.0f}% de uso ({free_gb:.1f}G livres "
                    f"de {total_gb:.1f}G). Atingiu o limiar critico de {ALERT_DISK_CRIT_PCT}%."
                ),
                details=f"total={total_gb:.1f}G used={usage.used / 1024**3:.1f}G free={free_gb:.1f}G",
            )
        elif pct >= ALERT_DISK_WARN_PCT:
            registry.add(
                severity=1,
                category="disk",
                title=f"Disco em alerta: {pct:.0f}% utilizado",
                message=(
                    f"Disco em / esta com {pct:.0f}% de uso ({free_gb:.1f}G livres). "
                    f"Atingiu o limiar de alerta de {ALERT_DISK_WARN_PCT}%."
                ),
                details=f"total={total_gb:.1f}G free={free_gb:.1f}G",
            )
    except Exception as e:
        logger.warning("Cannot check disk: %s", e)


def check_contracts_storage_guard(
    registry: AlertRegistry,
    *,
    env: dict[str, str] | None = None,
    free_bytes: int | None = None,
) -> None:
    """Alert on the same absolute watermark the contracts storage guard enforces.

    The percentage disk check above can stay at "warning" (e.g. 89.7% used on a
    503G disk) while the collector already refuses every batch below
    ``STORAGE_RETENTION_LOW_FREE_BYTES`` (50 GiB in production). That is what
    happened on 23-25/11/2026: ingestion stopped, the market radar went
    ``source_stale`` after 48 h, and the cause was visible only in the journal.
    """
    source = os.environ if env is None else env
    if (source.get("STORAGE_RETENTION_APPLY") or "0").strip() != "1":
        return
    space_path = (source.get("STORAGE_RETENTION_SPACE_PATH") or "").strip()
    try:
        low_free = int((source.get("STORAGE_RETENTION_LOW_FREE_BYTES") or "0").strip())
    except ValueError:
        low_free = 0
    if not space_path or low_free <= 0:
        registry.add(
            severity=1,
            category="storage_guard",
            title="Guard de armazenamento de contratos sem configuracao valida",
            message=(
                "STORAGE_RETENTION_APPLY=1 exige STORAGE_RETENTION_SPACE_PATH e "
                "STORAGE_RETENTION_LOW_FREE_BYTES positivos; a coleta PNCP falha fechada sem eles."
            ),
        )
        return
    try:
        warn_ratio = float((source.get("ALERT_STORAGE_GUARD_WARN_RATIO") or "1.10").strip())
    except ValueError:
        warn_ratio = 1.10
    if free_bytes is None:
        try:
            free_bytes = int(shutil.disk_usage(space_path).free)
        except OSError as exc:
            registry.add(
                severity=2,
                category="storage_guard",
                title="Espaco livre do guard de contratos desconhecido",
                message=f"Nao foi possivel medir {space_path}; ausencia de medida nao e folga.",
                details=str(exc),
            )
            return
    gib = 1024**3
    details = json.dumps(
        {
            "space_path": space_path,
            "free_bytes": free_bytes,
            "low_free_bytes": low_free,
            "shortfall_bytes": max(0, low_free - free_bytes),
        }
    )
    if free_bytes < low_free:
        registry.add(
            severity=2,
            category="storage_guard",
            title="Coleta de contratos PNCP bloqueada pelo guard de armazenamento",
            message=(
                f"{free_bytes / gib:.1f} GiB livres em {space_path}, abaixo do minimo de "
                f"{low_free / gib:.1f} GiB exigido por STORAGE_RETENTION_LOW_FREE_BYTES. "
                "pncp-contracts recusa todos os lotes (saida 73) e o radar de mercado fica "
                f"source_stale apos 48 h. Acao: liberar ao menos {(low_free - free_bytes) / gib:.1f} GiB "
                "nesse sistema de arquivos."
            ),
            details=details,
        )
    elif free_bytes < low_free * warn_ratio:
        registry.add(
            severity=1,
            category="storage_guard",
            title="Espaco livre perto do bloqueio da coleta de contratos PNCP",
            message=(
                f"{free_bytes / gib:.1f} GiB livres em {space_path}; a coleta para abaixo de "
                f"{low_free / gib:.1f} GiB. Liberar espaco antes do bloqueio."
            ),
            details=details,
        )


def check_db_online(registry: AlertRegistry) -> None:
    """Check PostgreSQL connectivity via psql."""
    logger.debug("Checking DB connectivity")
    try:
        result = subprocess.run(  # noqa: S603 — shell=False default
            ["psql", DEFAULT_DSN, "-c", "SELECT 1 AS ok", "-t", "-A"],  # noqa: S607 — psql resolved from PATH in production VPS
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0 or "1" not in result.stdout.strip():
            registry.add(
                severity=2,
                category="db",
                title="Banco de dados offline",
                message=(
                    "Nao foi possivel conectar ao PostgreSQL. "
                    f"psql retornou codigo {result.returncode}: {result.stderr.strip()[:200]}"
                ),
                details=result.stderr.strip()[:500] if result.stderr else "",
            )
    except subprocess.TimeoutExpired:
        registry.add(
            severity=2,
            category="db",
            title="Banco de dados offline (timeout)",
            message="Conexao com PostgreSQL excedeu o limite de 10 segundos.",
        )
    except FileNotFoundError:
        registry.add(
            severity=1,
            category="db",
            title="psql nao encontrado",
            message="O comando psql nao esta disponivel no PATH.",
        )
    except Exception as e:
        registry.add(
            severity=2,
            category="db",
            title="Erro ao verificar banco de dados",
            message=str(e),
        )


def check_storage_box(registry: AlertRegistry) -> None:
    """Check if Storage Box is mounted and accessible."""
    logger.debug("Checking Storage Box mount")
    if not os.path.ismount(STORAGE_BOX_MOUNT):
        if REQUIRE_STORAGE_BOX:
            registry.add(
                severity=2,
                category="storage",
                title="Storage Box desmontado",
                message=(
                    f"O ponto de montagem {STORAGE_BOX_MOUNT} nao esta montado. Backups para Storage Box podem falhar."
                ),
            )
        else:
            registry.add(
                severity=0,
                category="storage",
                title="Storage Box opcional nao montado",
                message=(
                    f"SKIP: {STORAGE_BOX_MOUNT} nao montado (REQUIRE_STORAGE_BOX!=1). "
                    "Off-site backup is a separate campaign gate."
                ),
            )
        return

    try:
        entries = os.listdir(STORAGE_BOX_MOUNT)
        logger.debug("Storage Box OK (%d entries)", len(entries))
    except PermissionError:
        registry.add(
            severity=2,
            category="storage",
            title="Storage Box sem permissao",
            message=(f"Storage Box montado em {STORAGE_BOX_MOUNT} mas sem permissao de leitura."),
        )
    except Exception as e:
        registry.add(
            severity=1,
            category="storage",
            title="Storage Box inacessivel",
            message=f"Erro ao acessar {STORAGE_BOX_MOUNT}: {e}",
        )


def check_backup(registry: AlertRegistry) -> None:
    """Check if backup ran recently by inspecting backup log."""
    logger.debug("Checking backup status")
    log_path = Path(BACKUP_LOG_FILE)
    if not log_path.exists():
        # Fallback: recent local dump files count as local-backup proof
        dump_dir = Path(LOCAL_BACKUP_DIR)
        dumps = (
            sorted(dump_dir.glob("*.dump"), key=lambda x: x.stat().st_mtime, reverse=True) if dump_dir.is_dir() else []
        )
        if dumps:
            age_h = (datetime.now(UTC).timestamp() - dumps[0].stat().st_mtime) / 3600
            if age_h <= ALERT_BACKUP_MAX_HOURS:
                logger.debug("Local dump OK age=%.1fh file=%s", age_h, dumps[0].name)
                return
            registry.add(
                severity=2,
                category="backup",
                title=f"Backup local desatualizado ({age_h:.0f}h)",
                message=f"Dump mais recente {dumps[0].name} tem {age_h:.0f}h (limite {ALERT_BACKUP_MAX_HOURS}h).",
            )
            return
        registry.add(
            severity=1,
            category="backup",
            title="Log de backup nao encontrado",
            message=f"Arquivo de log de backup nao encontrado em {BACKUP_LOG_FILE}. "
            "Nao foi possivel verificar o status do ultimo backup.",
        )
        return

    try:
        content = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        registry.add(
            severity=1,
            category="backup",
            title="Erro ao ler log de backup",
            message=str(e),
        )
        return

    # Find most recent LOG_JSON entry
    last_timestamp = None
    last_status = None
    for line in reversed(content.splitlines()):
        if "LOG_JSON:" in line:
            try:
                log_entry = json.loads(line.split("LOG_JSON:", 1)[1].strip())
                last_timestamp = log_entry.get("timestamp")
                last_status = log_entry.get("status")
                break
            except (json.JSONDecodeError, IndexError):
                continue

    if last_status == "failed":
        registry.add(
            severity=2,
            category="backup",
            title="Ultimo backup falhou",
            message=f"O ultimo backup em {last_timestamp} falhou.",
        )
        return

    # Check if backup ran within the expected window
    if last_timestamp:
        try:
            last_time = datetime.fromisoformat(last_timestamp)
            now = datetime.now(UTC)
            hours_ago = (now - last_time).total_seconds() / 3600
            if hours_ago > ALERT_BACKUP_MAX_HOURS:
                registry.add(
                    severity=2,
                    category="backup",
                    title=f"Backup desatualizado ({hours_ago:.0f}h atras)",
                    message=(
                        f"O ultimo backup foi ha {hours_ago:.0f} horas "
                        f"({last_timestamp}). O limite e de {ALERT_BACKUP_MAX_HOURS}h."
                    ),
                )
        except (ValueError, TypeError):
            pass
    else:
        registry.add(
            severity=1,
            category="backup",
            title="Nenhum backup encontrado no log",
            message="Nao foram encontrados registros de backup no arquivo de log.",
        )


def check_api_keys(registry: AlertRegistry) -> None:
    """Check that required API keys are set and warn about optional ones.

    When ALERT_SCOPE=contracts, non-contracts keys are informational only so
    the contracts operational host is not failed for dormant capabilities.
    """
    logger.debug("Checking API keys")
    for key, purpose in REQUIRED_API_KEYS:
        value = os.getenv(key, "")
        if not value:
            sev = 0 if (ALERT_SCOPE == "contracts" and key in _NON_CONTRACTS_KEYS) else 1
            registry.add(
                severity=sev,
                category="api_key",
                title=f"API key faltando: {key}",
                message=(
                    f"A chave {key} ({purpose}) nao esta configurada no arquivo .env ou ambiente."
                    + (" [scope=contracts: info only]" if sev == 0 else "")
                ),
                details=f"Service: {purpose}",
            )

    # Check PORTAL_TRANSPARENCIA_API_KEY (optional, but warn if present but empty)
    portal_key = os.getenv("PORTAL_TRANSPARENCIA_API_KEY", "")
    if not portal_key:
        registry.add(
            severity=0,
            category="api_key",
            title="API key Portal da Transparencia nao configurada",
            message=(
                "PORTAL_TRANSPARENCIA_API_key nao esta configurada. "
                "O crawler do Portal da Transparencia pode ser afetado."
            ),
        )


def _should_check_pncp_contract_freshness() -> bool:
    raw = (os.getenv("PNCP_FRESHNESS_ALERTS") or "").strip().lower()
    if raw in {"0", "false", "no"}:
        return False
    if raw in {"1", "true", "yes"}:
        return True
    return Path("/opt/extra-consultoria").is_dir() and Path("/var/lib/extra-consultoria").is_dir()


def check_pncp_contract_freshness(
    registry: AlertRegistry,
    contract: dict[str, Any] | None = None,
) -> None:
    """Fail-closed PNCP contracts freshness via the versioned contract producer.

    Host-only by default (or PNCP_FRESHNESS_ALERTS=1). UNKNOWN/STALE are critical;
    DEGRADED is a warning. An active timer is not treated as FRESH.
    """
    if contract is None and not _should_check_pncp_contract_freshness():
        return
    from scripts.ops.pncp_contract_freshness import (  # noqa: PLC0415
        build_contract,
        collect_snapshot,
        evaluate_for_alerts,
    )

    artifact = contract
    if artifact is None:
        snapshot_env = (os.getenv("PNCP_FRESHNESS_SNAPSHOT") or "").strip()
        snapshot_path = Path(snapshot_env) if snapshot_env else None
        try:
            snapshot = collect_snapshot(live=True, snapshot_path=snapshot_path)
            artifact = build_contract(snapshot)
        except Exception as exc:
            registry.add(
                severity=2,
                category="freshness",
                title="PNCP contracts freshness UNKNOWN",
                message="Freshness contract producer failed; absence of evidence is not FRESH.",
                details=str(exc),
            )
            return
    severity, title, message = evaluate_for_alerts(artifact)
    if severity <= 0:
        return
    registry.add(
        severity=severity,
        category="freshness",
        title=title,
        message=message,
        details=json.dumps(
            {
                "status": artifact.get("status"),
                "reason_codes": artifact.get("reason_codes"),
                "current_lag_hours": artifact.get("current_lag_hours"),
                "latest_successful_closed_window": artifact.get("latest_successful_closed_window"),
                "unresolved_window_count": artifact.get("unresolved_window_count"),
                "oldest_unresolved_gap": artifact.get("oldest_unresolved_gap"),
                "last_run_at": artifact.get("last_run_at"),
                "next_run_at": artifact.get("next_run_at"),
                "last_error": artifact.get("last_error"),
                "backup_freshness": artifact.get("backup_freshness"),
                "checkpoint_health": artifact.get("checkpoint_health"),
                "deployed_sha": artifact.get("deployed_sha"),
                "health_exit": artifact.get("health_exit"),
            },
            default=str,
        ),
    )


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def run_checks(dry_run: bool = False) -> AlertRegistry:
    """Run all alert checks and optionally send notifications.

    Args:
        dry_run: If True, do not send notifications.

    Returns:
        AlertRegistry with all triggered alerts.
    """
    registry = AlertRegistry()

    # Infrastructure checks
    check_disk(registry)
    check_contracts_storage_guard(registry)
    check_db_online(registry)
    check_storage_box(registry)
    check_backup(registry)

    # Crawl checks (requires DB — skip if DB is down)
    if not any(a["category"] == "db" and a["severity"] >= 2 for a in registry.alerts):
        check_consecutive_crawl_failures(registry, ALERT_CONSECUTIVE_FAILURES)

    check_pncp_contract_freshness(registry)

    # API key checks
    check_api_keys(registry)

    # Log results
    if registry.alerts:
        by_severity: dict[int, int] = {}
        for a in registry.alerts:
            by_severity[a["severity"]] = by_severity.get(a["severity"], 0) + 1
        logger.info(
            "Alert check: %d alerts (critical=%d, warn=%d, info=%d)",
            len(registry.alerts),
            by_severity.get(2, 0),
            by_severity.get(1, 0),
            by_severity.get(0, 0),
            extra={"extra_data": {"alerts": registry.alerts, "dry_run": dry_run}},
        )
    else:
        logger.info("Alert check: no alerts triggered")

    # Send notifications for critical/warning alerts (unless dry-run)
    if not dry_run and registry.alerts:
        _send_alert_notifications(registry)

    return registry


def _send_alert_notifications(registry: AlertRegistry) -> None:
    """Dispatch through an independent persistent fallback ledger."""
    from scripts.ops.alert_pipeline import AlertEvent, dispatch_alert  # noqa: PLC0415

    critical = [a for a in registry.alerts if a["severity"] >= 2]
    warnings = [a for a in registry.alerts if a["severity"] == 1]

    if critical:
        subject = f"[CRITICO] {critical[0]['title']}"
        body_lines = [f"Foram detectados {len(critical)} alertas criticos e {len(warnings)} alertas no sistema.\n"]
        for a in critical:
            body_lines.append(f"[CRITICO] {a['title']}")
            body_lines.append(f"  {a['message']}")
            body_lines.append("")
        for a in warnings:
            body_lines.append(f"[ALERTA] {a['title']}")
            body_lines.append(f"  {a['message']}")
            body_lines.append("")

        registry.delivery_results.append(
            dispatch_alert(
                AlertEvent(
                    title=subject,
                    body="\n".join(body_lines).strip(),
                    severity="critical",
                    source="check-alerts",
                    next_action="Inspect health/freshness artifacts and failing unit journals",
                ),
                dry_run=False,
            )
        )

    elif warnings:
        # Only send warnings if there are no critical issues
        subject = f"[ALERTA] {warnings[0]['title']}"
        body_lines = [f"Foram detectados {len(warnings)} alertas no sistema.\n"]
        for a in warnings:
            body_lines.append(f"[ALERTA] {a['title']}")
            body_lines.append(f"  {a['message']}")
            body_lines.append("")

        registry.delivery_results.append(
            dispatch_alert(
                AlertEvent(
                    title=subject,
                    body="\n".join(body_lines).strip(),
                    severity="warning",
                    source="check-alerts",
                    next_action="Inspect health/freshness artifacts and failing unit journals",
                ),
                dry_run=False,
            )
        )


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Extra Consultoria — Periodic Alert Checker",
    )
    p.add_argument("--json", action="store_true", help="JSON output")
    p.add_argument("--dry-run", action="store_true", help="Check only, do not send notifications")
    p.add_argument("--test", action="store_true", help="Send a test alert to verify notification pipeline")
    p.add_argument(
        "--service-mode",
        action="store_true",
        help="Return success after checks are durably recorded; alert severity remains in JSON",
    )
    p.add_argument(
        "--threshold",
        type=int,
        default=ALERT_CONSECUTIVE_FAILURES,
        help=f"Consecutive failure threshold (default: {ALERT_CONSECUTIVE_FAILURES})",
    )
    return p.parse_args()


def main() -> int:
    args = parse_args()
    set_correlation_id()

    if args.threshold != ALERT_CONSECUTIVE_FAILURES:
        globals()["ALERT_CONSECUTIVE_FAILURES"] = args.threshold

    if args.test:
        # Send a test notification
        from scripts.notify import dispatch as test_dispatch  # noqa: PLC0415

        logger.info("Sending test alert...")
        results = test_dispatch(
            "[TESTE] Alerta de teste — Sistema de Monitoramento",
            (
                "Este e um alerta de teste do sistema de monitoramento.\n\n"
                "Se voce recebeu esta mensagem, o pipeline de notificacao "
                "esta configurado corretamente.\n\n"
                f"Host: {os.uname().nodename}\n"
                f"Timestamp: {datetime.now(UTC).isoformat()}"
            ),
        )
        for r in results:
            status = "OK" if r["success"] else "FAIL"
            print(f"  [{status}] {r['channel']}: {r['message']}")
        all_ok = all(r["success"] for r in results)
        return 0 if all_ok else 2

    registry = run_checks(dry_run=args.dry_run)

    if args.json:
        print(json.dumps(registry.to_dict(), ensure_ascii=False, default=str, indent=2))
    else:
        print(f"Alert Check — {registry.to_dict()['timestamp']}")
        print(f"Host: {os.uname().nodename}")
        print()
        if not registry.alerts:
            print("  No alerts triggered.")
        else:
            for a in registry.alerts:
                sev_label = {0: "INFO", 1: "WARN", 2: "CRIT"}.get(a["severity"], "?")
                print(f"  [{sev_label}] [{a['category']}] {a['title']}")
                print(f"           {a['message']}")
                print()

        critical_count = sum(1 for a in registry.alerts if a["severity"] >= 2)
        warning_count = sum(1 for a in registry.alerts if a["severity"] == 1)
        print(f"Total: {len(registry.alerts)} alerts (critical={critical_count}, warnings={warning_count})")

    if args.service_mode:
        # A critical observed condition is data, not a crash of this checker.
        # Unhandled checker/ledger failures still exit non-zero before here.
        return 0

    exit_code = 0
    if registry.has_critical():
        exit_code = 2
    elif registry.has_warnings():
        exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())

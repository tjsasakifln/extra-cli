#!/usr/bin/env python3
"""Resumable 90-day PNCP contracts pilot (K3.2 / NEXT-30D).

Why not only ``monitor.py --source contracts --mode full``?
  National volume is ~500k contracts / 90d. Holding all raw rows then one giant
  JSON upsert is unsafe on modest RAM. This runner:

  1. Uses the same windowing + checkpoint as contracts_crawler (mode=full)
  2. Fetches page-by-page, transforms, upserts in batches
  3. Marks windows complete ONLY when no page errors (partial-window fix)
  4. Writes evidence JSON for go/no-go

Semantics:
  - Pilot ``status=success`` requires FULL planned window coverage (not path proof).
  - A clean 1-day window is ``path_proof`` only; never upgrades partial → success.
  - ``partial`` / ``failed`` always force go_no_go_3y=NO-GO.

Usage:
  PYTHONPATH=. python3 scripts/crawl/run_contracts_90d_pilot.py \\
    --dsn "$DATABASE_URL" \\
    --output-json output/contracts/pilot-90d-next30d.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import re
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg2
from psycopg2.extras import RealDictCursor

_PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from scripts.contracts_truth import PaginationReconcile  # noqa: E402
from scripts.crawl import contracts_crawler as _cc  # noqa: E402
from scripts.crawl.contracts_crawler import (  # noqa: E402
    CONTRACTS_FULL_DAYS,
    CONTRACTS_JANELA_DELAY,
    CONTRACTS_MAX_PAGES,
    CONTRACTS_REQUEST_DELAY,
    CONTRACTS_WINDOW_DAYS,
    CrawlCheckpoint,
    FetchStatus,
    _fetch_page,
    _fmt,
    transform,
)
from scripts.crawl.contracts_truth_persistence import stamp_contract_truth_labels  # noqa: E402
from scripts.crawl.population_convergence import tail_page_numbers  # noqa: E402
from scripts.crawl.run_evidence import (  # noqa: E402
    assert_checkpoint_run_id,
    assert_proof_run_coherence,
    bind_checkpoint_run_id,
    build_run_evidence,
    get_git_meta,
    new_run_id,
    sha256_file,
)

logger = logging.getLogger("contracts_90d_pilot")

UPSERT_BATCH = int(os.getenv("CONTRACTS_UPSERT_BATCH", "500"))
EXIT_RETENTION_DEGRADED = 78
# Isolate pilot checkpoints from concurrent short runs that share mode=full.
DEFAULT_PILOT_CKPT_DIR = str(_PROJECT_ROOT / "data" / "contracts_checkpoints" / "a5_next30d")

# Pilot-level page retries (on top of contracts_crawler internal retries).
# Production may widen the *time window* for transient PNCP load-balancer
# bursts.  The budget remains finite and every failed page still makes the
# source window partial/fail-closed.
_PAGE_RETRY_MAX = max(0, int(os.getenv("CONTRACTS_PAGE_RETRY_MAX", "3")))
_PAGE_RETRY_BASE_SECONDS = max(0.0, float(os.getenv("CONTRACTS_PAGE_RETRY_BASE_SECONDS", "1")))
_PAGE_RETRY_CAP_SECONDS = max(
    _PAGE_RETRY_BASE_SECONDS,
    float(os.getenv("CONTRACTS_PAGE_RETRY_CAP_SECONDS", "30")),
)
_WINDOW_RETRY_MAX = max(0, int(os.getenv("CONTRACTS_WINDOW_RETRY_MAX", "0")))
_WINDOW_RETRY_DELAY_SECONDS = max(0.0, float(os.getenv("CONTRACTS_WINDOW_RETRY_DELAY_SECONDS", "60")))
_PAGE_RETRYABLE = frozenset(
    {
        FetchStatus.HTTP_RATE_LIMIT,
        FetchStatus.HTTP_SERVER_ERROR,
        FetchStatus.CONNECTION_FAILED,
    }
)
# Source-outage breaker. PNCP answers HTTP 503 for every window during its
# nightly unavailability (~04:00-04:35 America/Sao_Paulo). Without a breaker
# each attempt spent the whole page retry budget on all seven windows, i.e.
# 42 requests per attempt against an upstream that is down. Once this many
# consecutive windows end only in transient upstream page failures, the
# remaining windows are deferred (never marked complete) and the attempt ends
# early so the runner can replay after a longer pause. 0 disables the breaker.
_SOURCE_OUTAGE_WINDOWS = max(0, int(os.getenv("CONTRACTS_SOURCE_OUTAGE_WINDOWS", "2")))
_TRANSIENT_PAGE_ERROR = re.compile(
    r"^page\s+\d+:\s*\[(http_server_error|connection_failed|http_rate_limit|rate_limit)\]",
    re.IGNORECASE,
)


def utc_today(now: datetime | None = None) -> date:
    """Return the PNCP operational date in UTC, independent of host TZ."""
    instant = now or datetime.now(UTC)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    return instant.astimezone(UTC).date()


def iter_planned_window_keys(start: date, end: date, window_days: int = CONTRACTS_WINDOW_DAYS) -> list[str]:
    """Date-window keys the pilot will attempt between start and end.

    Keys use the same ``YYYYMMDD_YYYYMMDD`` format as ``run_pilot`` /
    ``contracts_crawler`` (``_fmt(start)_fmt(end)``).
    """
    if window_days < 1 or start >= end:
        return []
    keys: list[str] = []
    cur = start
    while cur < end:
        window_end = min(cur + timedelta(days=window_days - 1), end)
        keys.append(f"{_fmt(cur)}_{_fmt(window_end)}")
        cur = window_end + timedelta(days=1)
    return keys


def count_planned_windows(start: date, end: date, window_days: int = CONTRACTS_WINDOW_DAYS) -> int:
    """Number of date windows the pilot will attempt between start and end."""
    return len(iter_planned_window_keys(start, end, window_days))


def closed_crawl_range(today: date, days: int) -> tuple[date, date, date]:
    """Return (start, inclusive_end, exclusive_end) for exactly N closed days."""
    if days < 1:
        raise ValueError("days must be >= 1")
    return today - timedelta(days=days), today - timedelta(days=1), today


def classify_incident_error_text(message: str) -> dict[str, Any]:
    """Operator-facing four-way classification required by incident #458."""
    text = message.lower()
    if "source_population_drift" in text:
        return {
            "class": "upstream_contract",
            "transience": "transient",
            "owner": "pncp",
        }
    if error_indicates_timeout(text) or "rate_limit" in text or "http_server_error" in text:
        return {"class": "transient", "transience": "transient", "owner": "transport_or_pncp"}
    if (
        "upsert failed" in text
        or "persist" in text
        or "checkpoint" in text
        or "local_transform" in text
    ):
        return {"class": "local_corruption", "transience": "permanent", "owner": "extra-cli"}
    if "http_client_error" in text:
        return {"class": "permanent", "transience": "permanent", "owner": "request_contract"}
    return {"class": "permanent", "transience": "unknown", "owner": "unknown"}


def error_indicates_timeout(message: str) -> bool:
    """Recognize the typed status and real urllib timeout spellings."""
    text = str(message or "").lower()
    return any(token in text for token in ("timeout", "timed out", "connection_failed"))


def should_replay_mutable_window(
    errors: Sequence[str],
    *,
    pages_exhausted: bool,
    persistence_failed: bool,
    retries_used: int,
    max_retries: int,
) -> bool:
    """Retry a fully read window only when source drift is the sole failure.

    The replay starts from page 1 and must independently converge. It never
    turns the discarded mixed-population pass into success.
    """
    return bool(
        errors
        and pages_exhausted
        and not persistence_failed
        and retries_used < max(0, int(max_retries))
        and all(str(error).startswith("source_population_drift:") for error in errors)
    )


def is_source_outage_window(
    status: str,
    errors: Sequence[str],
    *,
    persistence_failed: bool,
) -> bool:
    """True when a window ended only because PNCP pages kept failing upstream.

    Only typed transient page failures (5xx, connection, rate limit) count.
    Population drift, persistence, schema or request-contract errors are not an
    outage and never trip the breaker.
    """
    return bool(
        status in {"failed", "partial"}
        and not persistence_failed
        and errors
        and all(_TRANSIENT_PAGE_ERROR.match(str(error).strip()) for error in errors)
    )


def remaining_window_keys(
    cur: date,
    *,
    today: date,
    closed_through: date,
    window_days: int,
) -> list[str]:
    """Window keys ``run_pilot`` would still visit from ``cur`` (same boundaries)."""
    keys: list[str] = []
    while cur < today:
        window_end = min(cur + timedelta(days=window_days - 1), closed_through)
        keys.append(f"{_fmt(cur)}_{_fmt(window_end)}")
        cur = window_end + timedelta(days=1)
    return keys


def evaluate_window_completion(
    window_errors: list[str],
    *,
    pages_exhausted: bool,
    last_total_pages: int,
    page: int,
    max_pages: int,
    first_total_registros: int | None = None,
    last_total_registros: int | None = None,
    first_total_paginas: int | None = None,
    last_total_paginas: int | None = None,
    seen_ids: Iterable[str] | None = None,
    tail_ids: Iterable[str] | None = None,
    totals_sequence: Sequence[int] | None = None,
    page_id_sequences: Sequence[tuple[int, tuple[str, ...]]] | None = None,
    pass_count: int = 1,
    persisted: int | None = None,
    fetched: int | None = None,
    rejected: int = 0,
    timeout: bool = False,
    checkpoint_committed: bool = True,
    persistence_failed: bool = False,
    state_committed: bool = True,
    elapsed_seconds: float = 0.0,
    unique_ids: int = 0,
) -> tuple[bool, list[str]]:
    """Decide whether a date window may be marked complete (shipped predicate).

    A window is complete only when there are no errors AND pages were fully
    exhausted (or the API returned a legitimate zero on the first page path).
    Hitting ``max_pages`` without exhausting ``total_pages`` is incomplete.
    Source ``totalRegistros`` drift is not success unless a limited tail pass
    proves every newly appeared id was seen.

    Returns:
        (fully_ok, errors) — errors may be extended with a max-pages message.
    """
    from scripts.contracts_truth import DRIFT_CONVERGED, DRIFT_OK
    from scripts.crawl.population_convergence import (
        classify_window_population,
        format_window_error,
    )

    errors = list(window_errors)
    if not pages_exhausted and last_total_pages and page <= last_total_pages and page > max_pages:
        errors.append(f"Hit CONTRACTS_MAX_PAGES={max_pages} before total_pages={last_total_pages}; window incomplete")
    if first_total_registros is not None and last_total_registros is not None:
        decision = classify_window_population(
            first_total_registros=first_total_registros,
            last_total_registros=last_total_registros,
            first_total_paginas=first_total_paginas,
            last_total_paginas=last_total_paginas if last_total_paginas is not None else last_total_pages,
            unique_ids=unique_ids or len(set(seen_ids or ())),
            seen_ids=seen_ids or (),
            tail_ids=tail_ids or (),
            totals_sequence=totals_sequence or (),
            page_id_sequences=page_id_sequences or (),
            pass_count=pass_count,
            persisted=persisted,
            fetched=fetched,
            rejected=rejected,
            timeout=timeout,
            checkpoint_committed=checkpoint_committed,
            persistence_failed=persistence_failed,
            state_committed=state_committed,
            elapsed_seconds=elapsed_seconds,
        )
        if decision.status not in {DRIFT_OK, DRIFT_CONVERGED}:
            errors.append(format_window_error(decision))
            if first_total_registros != last_total_registros:
                errors.append(
                    f"source_population_drift:totalRegistros {first_total_registros} -> {last_total_registros}"
                )
    fully_ok = not errors
    return fully_ok, errors


def evaluate_pilot_status(
    totals: dict[str, Any],
    *,
    planned_windows: int | None = None,
    require_full_coverage: bool = False,
) -> str:
    """Map pilot window counters to terminal status string.

    Path-level (default, ``require_full_coverage=False``):
      - success if windows_failed==0 and windows_ok>0 (legacy path proof)
      - partial if windows_ok>0 with failures
      - failed otherwise

    Full pilot (``require_full_coverage=True``, used by ``run_pilot``):
      - success ONLY when windows_failed==0, page_errors==0, planned_windows>0,
        and (windows_ok + windows_skipped_resume) >= planned_windows
      - all-skipped_resume that covers planned counts as success
      - windows_ok>0 but incomplete coverage → partial
      - nothing ok → failed

    Note: path_proof existence must NEVER alone imply pilot success.
    """
    windows_ok = int(totals.get("windows_ok") or 0)
    windows_failed = int(totals.get("windows_failed") or 0)
    windows_partial = int(totals.get("windows_partial") or 0)
    windows_skipped = int(totals.get("windows_skipped_resume") or 0)
    page_errors = int(totals.get("page_errors") or 0)
    covered = windows_ok + windows_skipped

    if require_full_coverage:
        planned = int(planned_windows or 0)
        if windows_failed == 0 and windows_partial == 0 and page_errors == 0 and planned > 0 and covered >= planned:
            return "success"
        # Progress without full clean coverage (incl. skipped_resume short of planned)
        if windows_ok > 0 or windows_skipped > 0 or windows_partial > 0:
            return "partial"
        return "failed"

    # Path-level / backward-compatible (no full-coverage requirement)
    if windows_failed == 0 and windows_partial == 0 and windows_ok > 0:
        return "success"
    if windows_ok > 0 or windows_partial > 0:
        return "partial"
    return "failed"


def evaluate_go_no_go(
    status: str,
    criteria: dict[str, Any],
    *,
    days: int | None = None,
    min_days_for_3y: int = 90,
) -> tuple[str, str]:
    """Map terminal status + criteria to (go_no_go_3y, reason).

    Rules:
    - partial / failed / running always force NO-GO
    - short pilots (days < min_days_for_3y) never authorize 3y expansion
    - success alone is insufficient without required criteria and day span
    """
    if status in {"partial", "failed", "running"}:
        return (
            "NO-GO",
            "Pilot incomplete, partial windows, or residual errors — "
            "fix before 3y expansion. path_proof alone is not full-pilot success.",
        )
    if status != "success":
        return ("NO-GO", f"Unknown or non-success status={status!r}")

    if days is not None and int(days) < int(min_days_for_3y):
        return (
            "NO-GO",
            f"Pilot span days={days} < {min_days_for_3y}; "
            "short/path pilots cannot authorize unsupervised 3y expansion.",
        )

    required = (
        "P1_run_status",
        "P2_date_span",
        "P5_no_residual_page_errors",
        "P7_sample_fields",
        "P8_full_window_coverage",
    )
    missing = [k for k in required if not criteria.get(k)]
    if missing:
        return (
            "NO-GO",
            f"Success status but criteria failed: {', '.join(missing)}",
        )
    return (
        "GO",
        "Pilot completed all planned windows without page errors; "
        "schema upsert OK; sample fields populated; span meets 90d floor.",
    )


def _fetch_page_with_retry(
    data_ini: str,
    data_fim: str,
    page: int,
    *,
    max_retries: int = _PAGE_RETRY_MAX,
    run_id: str | None = None,
    query_kind: str = "publication",
    telemetry: list[dict[str, Any]] | None = None,
    sleeper: Callable[[float], None] = time.sleep,
    jitter: Callable[[float, float], float] = random.uniform,
    base_delay_seconds: float = _PAGE_RETRY_BASE_SECONDS,
    cap_delay_seconds: float = _PAGE_RETRY_CAP_SECONDS,
) -> Any:
    """Fetch one page with exponential backoff + jitter on 429/5xx/timeout.

    This wrapper owns the only retry budget. The lower-level fetch retry loop
    is disabled so attempts remain bounded and fully observable.
    """
    last = None
    for attempt in range(max_retries + 1):
        fetch_kwargs: dict[str, Any] = {}
        # The pilot wrapper owns the single bounded retry budget and telemetry;
        # disable the lower-level hidden loop to avoid multiplicative retries.
        fetch_kwargs["max_retries"] = 0
        if run_id is not None:
            fetch_kwargs["run_id"] = run_id
        if query_kind != "publication":
            fetch_kwargs["query_kind"] = query_kind
        last = _fetch_page(data_ini, data_fim, page, **fetch_kwargs)
        if telemetry is not None:
            telemetry.append(
                {
                    "page": page,
                    "attempt": attempt + 1,
                    "status": last.status.value,
                    "retryable": bool(last.status in _PAGE_RETRYABLE),
                    "classification": classify_page_failure(last),
                }
            )
        if not last.is_failure:
            return last
        if last.status not in _PAGE_RETRYABLE or attempt >= max_retries:
            return last
        # Exponential backoff with bounded additive jitter.  Cap includes the
        # jitter, so a configured production retry horizon remains auditable.
        base = min(float(cap_delay_seconds), float(base_delay_seconds) * (2**attempt))
        jitter_ceiling = min(base, max(0.0, float(cap_delay_seconds) - base))
        delay = base + jitter(0, jitter_ceiling)  # noqa: S311 — retry jitter, not crypto
        if telemetry is not None:
            telemetry[-1]["backoff_seconds"] = round(delay, 3)
        logger.warning(
            "Retryable page error %s page=%d attempt=%d/%d sleep=%.2fs: %s",
            last.status.value,
            page,
            attempt + 1,
            max_retries,
            delay,
            last.error_message,
        )
        sleeper(delay)
    return last


def classify_page_failure(result: Any) -> dict[str, Any] | None:
    """Classify terminal page failures without mistaking them for empty data."""
    if not getattr(result, "is_failure", True):
        return None
    status = result.status
    if status in _PAGE_RETRYABLE:
        return {"class": "transient", "owner": "upstream_or_transport"}
    if status == FetchStatus.HTTP_CLIENT_ERROR:
        return {"class": "permanent", "owner": "request_contract"}
    if status == FetchStatus.PARSE_FAILED:
        return {"class": "upstream_contract", "owner": "pncp"}
    return {"class": "permanent", "owner": "local_or_unknown"}


def _configure_checkpoint_dir(ckpt_dir: str | None) -> str:
    """Point contracts_crawler checkpoint I/O at an isolated directory."""
    from scripts.contracts_truth import resolve_checkpoint_dir

    path = str(resolve_checkpoint_dir(ckpt_dir or os.getenv("CONTRACTS_CHECKPOINT_DIR")))
    os.makedirs(path, exist_ok=True)
    os.environ["CONTRACTS_CHECKPOINT_DIR"] = path
    _cc.CONTRACTS_CHECKPOINT_DIR = path
    return path


def _record_contracts_ingestion_run(dsn: str, report: dict[str, Any]) -> None:
    """Write a completed/failed row for source=contracts (freshness_gate critical)."""
    import psycopg2

    totals = report.get("totals") or {}
    status = (
        "completed"
        if report.get("status") == "success"
        else ("partial" if report.get("status") == "partial" else "failed")
    )
    now = datetime.now(UTC)
    started = report.get("started_at") or now.isoformat()
    meta = {
        "run_id": report.get("run_id"),
        "pilot_status": report.get("status"),
        "go_no_go_3y": report.get("go_no_go_3y"),
        "pages": totals.get("pages"),
        "page_attempts": totals.get("page_attempts"),
        "page_retries": totals.get("page_retries"),
        "pages_reprocessed": totals.get("pages_reprocessed"),
        "windows_ok": totals.get("windows_ok"),
        "windows_partial": totals.get("windows_partial"),
        "query_kind": report.get("query_kind"),
    }
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO ingestion_runs (
                    source, started_at, finished_at, records_fetched, records_upserted,
                    entities_covered, status, error_message, metadata
                ) VALUES (
                    'contracts', %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                )
                """,
                (
                    started,
                    now,
                    int(totals.get("fetched") or 0),
                    int(totals.get("inserted") or 0),
                    0,
                    status,
                    None if status == "completed" else str(report.get("status")),
                    json.dumps(meta, default=str),
                ),
            )
        conn.commit()
        logger.info("ingestion_runs contracts status=%s inserted=%s", status, totals.get("inserted"))
    finally:
        conn.close()


def load_checkpoint(mode: str) -> CrawlCheckpoint:
    return _cc.load_checkpoint(mode)


def save_checkpoint(cp: CrawlCheckpoint) -> None:
    _cc.save_checkpoint(cp)


def _apply_run_id_to_checkpoint(
    checkpoint: CrawlCheckpoint,
    run_id: str,
    *,
    allow_cross_run_resume: bool | None = None,
    logical_job_id: str | None = None,
    campaign_id: str | None = None,
    incremental_days: int | None = None,
) -> list[str]:
    """Bind attempt ``run_id`` into checkpoint.meta.

    When ``logical_job_id`` is set (or env ``CONTRACTS_LOGICAL_JOB_ID``), uses the
    v2 checkpoint contract: same logical job may rebind attempt_run_id without
    failing. Different campaign/job still fail-closed unless explicitly allowed.

    Without logical_job_id, keeps legacy proof-strict binding:
    ``CONTRACTS_REQUIRE_SAME_RUN_ID=1`` (default) blocks foreign run_id unless
    ``CONTRACTS_ALLOW_CROSS_RUN_RESUME=1``.
    """
    cp_dict = checkpoint.to_dict()
    existing_meta = cp_dict.get("meta") or {}
    existing_run = existing_meta.get("run_id") or existing_meta.get("attempt_run_id")

    job = logical_job_id or os.getenv("CONTRACTS_LOGICAL_JOB_ID") or existing_meta.get("logical_job_id")
    # Incremental role implies stable logical job even on legacy checkpoints.
    if not job and (
        existing_meta.get("campaign_role") == "historical_contracts_incremental"
        or existing_meta.get("incremental_days") is not None
        or os.getenv("CONTRACTS_INCREMENTAL_MODE") == "1"
    ):
        from scripts.crawl.contracts_checkpoint_contract import (
            LOGICAL_JOB_INCREMENTAL,
        )

        job = LOGICAL_JOB_INCREMENTAL

    if job:
        from scripts.crawl.contracts_checkpoint_contract import (
            CheckpointContractError,
            apply_attempt_to_checkpoint_dict,
        )

        if allow_cross_run_resume is None:
            allow_cross_run_resume = os.getenv("CONTRACTS_ALLOW_CROSS_RUN_RESUME", "0") == "1"
        days = incremental_days
        if days is None and existing_meta.get("incremental_days") is not None:
            try:
                days = int(existing_meta["incremental_days"])
            except (TypeError, ValueError):
                days = None
        camp = campaign_id or existing_meta.get("campaign_id")
        try:
            bound = apply_attempt_to_checkpoint_dict(
                cp_dict,
                run_id,
                logical_job_id=str(job),
                campaign_id=str(camp) if camp else None,
                incremental_days=days,
                allow_foreign=bool(allow_cross_run_resume),
            )
        except CheckpointContractError as exc:
            raise ValueError(str(exc)) from exc
        checkpoint.meta = dict(bound.get("meta") or {})
        return list((checkpoint.meta or {}).get("previous_run_ids") or [])

    if allow_cross_run_resume is None:
        # Default STRICT for same-run proof binding: require explicit opt-in to
        # rebind foreign checkpoints. Operators set CONTRACTS_ALLOW_CROSS_RUN_RESUME=1
        # for long multi-session backfills.
        allow_env = os.getenv("CONTRACTS_ALLOW_CROSS_RUN_RESUME", "0") == "1"
        require_same = os.getenv("CONTRACTS_REQUIRE_SAME_RUN_ID", "1") == "1"
        allow_cross_run_resume = allow_env and not require_same
        if require_same and allow_env:
            allow_cross_run_resume = True
        elif require_same:
            allow_cross_run_resume = False

    if existing_run and existing_run != run_id and not allow_cross_run_resume:
        assert_checkpoint_run_id(cp_dict, run_id)

    bound = bind_checkpoint_run_id(cp_dict, run_id)
    meta = dict(bound.get("meta") or {})
    if existing_run and existing_run != run_id:
        meta["foreign_resume"] = True
    else:
        meta.setdefault("foreign_resume", False)
    bound["meta"] = meta
    checkpoint.meta = meta
    return list((checkpoint.meta or {}).get("previous_run_ids") or [])


def _contract_relation_sizes(conn: Any) -> dict[str, int]:
    """Measure each relation independently; free pages are not fungible."""

    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT relation_name,
                   CASE WHEN relation_oid IS NULL THEN 0
                        ELSE pg_total_relation_size(relation_oid) END::bigint
            FROM (VALUES
                ('pncp_supplier_contracts', to_regclass('public.pncp_supplier_contracts')),
                ('contract_version_history', to_regclass('public.contract_version_history')),
                ('contract_role_links', to_regclass('public.contract_role_links'))
            ) AS tracked(relation_name, relation_oid)
            """
        )
        return {str(name): int(size) for name, size in cur.fetchall()}
    finally:
        cur.close()


class StorageHeadroomRefusedError(RuntimeError):
    """The storage guard refused a contracts batch before any mutation.

    Typed so the run report, the incremental exit code and the alert checker
    can name the cause (``storage_low_free``) and the operator action instead
    of a generic ``service_failed``.
    """

    reason_code = "storage_low_free"

    def __init__(self, *, available: int, required: int, low_free: int, space_path: str) -> None:
        self.available = int(available)
        self.required = int(required)
        self.low_free = int(low_free)
        self.space_path = str(space_path)
        super().__init__(
            f"{self.reason_code}: storage retention preflight refused batch before mutation "
            f"after cleanup: available={self.available} required={self.required} "
            f"low_free={self.low_free}"
        )

    def as_evidence(self) -> dict[str, Any]:
        return {
            "reason_code": self.reason_code,
            "space_path": self.space_path,
            "available_bytes": self.available,
            "required_bytes": self.required,
            "low_free_bytes": self.low_free,
            "shortfall_bytes": max(0, self.required - self.available),
            "action": (
                f"Free at least {max(0, self.required - self.available)} bytes on the filesystem of "
                f"{self.space_path} (or lower STORAGE_RETENTION_LOW_FREE_BYTES with explicit approval). "
                "Ingestion stays blocked and downstream freshness turns stale until then."
            ),
        }


def _note_storage_refusal(report: dict[str, Any], exc: BaseException) -> None:
    if isinstance(exc, StorageHeadroomRefusedError):
        report["storage_refusal"] = {
            **exc.as_evidence(),
            "at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }


def _storage_preflight(
    conn: Any,
    payload: list[dict[str, Any]],
    *,
    writer_fence_already_held: bool,
) -> None:
    """Refuse a new mutation before commit when configured headroom is unsafe."""

    if os.getenv("STORAGE_RETENTION_APPLY", "0") != "1":
        return
    space_raw = os.getenv("STORAGE_RETENTION_SPACE_PATH", "")
    try:
        low_free = int(os.getenv("STORAGE_RETENTION_LOW_FREE_BYTES", "0"))
    except ValueError as exc:
        raise RuntimeError(
            "STORAGE_RETENTION_LOW_FREE_BYTES must be a positive integer when apply is enabled"
        ) from exc
    if low_free <= 0:
        raise RuntimeError(
            "STORAGE_RETENTION_LOW_FREE_BYTES must be positive when STORAGE_RETENTION_APPLY=1"
        )
    if not space_raw:
        raise RuntimeError(
            "STORAGE_RETENTION_SPACE_PATH is required when STORAGE_RETENTION_APPLY=1"
        )
    from scripts.ops.storage_retention import filesystem_free_bytes

    transport_bytes = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    factor = float(os.getenv("STORAGE_RETENTION_SAFETY_FACTOR", "1.25"))
    required = low_free + int(transport_bytes * factor)
    available = filesystem_free_bytes(Path(space_raw))
    if available < required:
        from scripts.ops.storage_retention import (
            DEFAULT_FILE_ROOTS,
            DEFAULT_RETENTION_LOCK_PATH,
            FilePolicy,
            run_retention,
        )

        configured_roots = os.getenv("STORAGE_RETENTION_FILE_ROOTS", "")
        roots = tuple(Path(item) for item in configured_roots.split(os.pathsep) if item) or DEFAULT_FILE_ROOTS
        existing_roots = tuple(root for root in roots if root.exists())
        preflight = run_retention(
            target_bytes=required - available,
            policy=FilePolicy(
                roots=existing_roots,
                min_age=timedelta(hours=float(os.getenv("STORAGE_RETENTION_MIN_AGE_HOURS", "24"))),
                protect_newest=int(os.getenv("STORAGE_RETENTION_PROTECT_NEWEST", "1")),
            ),
            apply=True,
            history_connection=None,
            lock_dir=Path(
                os.getenv("STORAGE_RETENTION_LOCK_PATH", str(DEFAULT_RETENTION_LOCK_PATH))
            ),
            space_path=Path(space_raw),
            minimum_free_bytes=required,
            safety_factor=1.0,
            max_reclaim_bytes=int(os.getenv("STORAGE_RETENTION_MAX_RECLAIM_BYTES", str(20 * 1024**3))),
            writer_fence_already_held=writer_fence_already_held,
        )
        available = filesystem_free_bytes(Path(space_raw))
        if preflight.status != "SATISFIED" or available < required:
            raise StorageHeadroomRefusedError(
                available=available,
                required=required,
                low_free=low_free,
                space_path=space_raw,
            )


def _retention_batch_key(payload: list[dict[str, Any]], unit_key: str) -> str:
    canonical = json.dumps(
        {"unit_key": unit_key, "payload": payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _claim_retention_batch(
    conn: Any, *, batch_key: str, unit_key: str, transport_bytes: int, growth_bytes: int
) -> tuple[str, str | None, dict[str, Any] | None]:
    claim_token = uuid.uuid4().hex
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO public.storage_retention_ledger (
                batch_key, unit_key, claim_token, state, transport_bytes, relation_growth_bytes
            ) VALUES (%s, %s, %s, 'CLAIMED', %s, %s)
            ON CONFLICT (batch_key) DO NOTHING
            RETURNING batch_key
            """,
            (batch_key, unit_key, claim_token, transport_bytes, growth_bytes),
        )
        claimed = cur.fetchone() is not None
        if claimed:
            conn.commit()
            return "CLAIMED_NEW", claim_token, None
        cur.execute(
            """
            SELECT state, lease_expires_at < NOW() AS lease_expired, report
            FROM public.storage_retention_ledger
            WHERE batch_key = %s
            FOR UPDATE
            """,
            (batch_key,),
        )
        existing = cur.fetchone()
        if existing and existing[0] == "CLAIMED" and bool(existing[1]):
            cur.execute(
                """
                UPDATE public.storage_retention_ledger
                SET state = 'ERROR', completed_at = NOW(),
                    report = jsonb_build_object(
                        'status', 'STALE_CLAIM_REQUIRES_RECONCILIATION',
                        'reason', 'lease expired; automatic replay refused to avoid double deletion'
                    )
                WHERE batch_key = %s
                """,
                (batch_key,),
            )
            conn.commit()
            return "STALE_CLAIM", None, None
        conn.commit()
        if not existing or existing[0] == "CLAIMED":
            return "CLAIM_IN_PROGRESS", None, None
        state = str(existing[0])
        existing_report = existing[2] if isinstance(existing[2], dict) else None
        if state == "SATISFIED":
            return "ALREADY_COMPLETED", None, existing_report
        if state == "DEGRADED":
            return "ALREADY_DEGRADED", None, existing_report
        return "ALREADY_ERROR", None, existing_report
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def _complete_retention_batch(
    conn: Any, batch_key: str, claim_token: str, result: dict[str, Any]
) -> None:
    raw_status = str(result.get("status") or "")
    state = (
        "SATISFIED"
        if raw_status in {"SATISFIED", "SATISFIED_REUSABLE", "WATERMARK_MET"}
        else "DEGRADED"
    )
    if raw_status == "RETENTION_ERROR_AFTER_COMMIT":
        state = "ERROR"
    cur = conn.cursor()
    try:
        cur.execute(
            """
            UPDATE public.storage_retention_ledger
            SET state = %s,
                filesystem_freed_bytes = %s,
                relation_reusable_bytes = %s,
                report = %s::jsonb,
                completed_at = NOW()
            WHERE batch_key = %s
              AND state = 'CLAIMED'
              AND claim_token = %s
            """,
            (
                state,
                int(result.get("filesystem_freed_bytes") or 0),
                int(result.get("relation_reusable_bytes") or 0)
                + int(result.get("canonical_reusable_bytes") or 0),
                json.dumps(result, ensure_ascii=False, default=str),
                batch_key,
                claim_token,
            ),
        )
        if cur.rowcount != 1:
            raise RuntimeError("retention ledger completion lost claim ownership")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def _upsert_batch(
    conn: Any,
    rows: list[dict],
    *,
    writer_fence_already_held: bool = False,
    retention_events: list[dict[str, Any]] | None = None,
    retention_unit_key: str | None = None,
) -> tuple[int, int]:
    """Upsert a batch; returns (inserted, skipped)."""
    if not rows:
        return 0, 0
    # Ensure source tag for RPC default path
    payload = []
    for r in rows:
        item = dict(r)
        item.setdefault("source", "pncp_contracts")
        # dates may be date objects
        for k in (
            "data_inicio",
            "data_fim",
            "data_publicacao",
            "data_assinatura",
            "data_publicacao_fonte",
            "data_atualizacao_fonte",
            "source_event_date",
            "query_window_start",
            "query_window_end",
            "source_updated_at",
        ):
            if item.get(k) is not None and not isinstance(item[k], str):
                item[k] = item[k].isoformat()
        payload.append(item)

    retention_enabled = os.getenv("STORAGE_RETENTION_ENABLED", "0") == "1"
    if retention_enabled:
        _storage_preflight(conn, payload, writer_fence_already_held=writer_fence_already_held)
    sizes_before = _contract_relation_sizes(conn) if retention_enabled else {}
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT action, contrato_id FROM upsert_pncp_supplier_contracts(%s::jsonb)",
            (json.dumps(payload),),
        )
        actions = cur.fetchall()
        stamp_contract_truth_labels(conn, payload)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()

    if retention_enabled:
        sizes_after = _contract_relation_sizes(conn)
        growth_by_relation = {
            name: max(0, size - sizes_before.get(name, 0))
            for name, size in sizes_after.items()
        }
        retention_event = _retain_storage_after_durable_batch(
            conn,
            payload,
            growth_bytes=sum(growth_by_relation.values()),
            growth_by_relation=growth_by_relation,
            writer_fence_already_held=writer_fence_already_held,
            retention_unit_key=retention_unit_key or "adhoc",
        )
        if retention_event is not None and retention_events is not None:
            retention_events.append(retention_event)

    inserted = sum(1 for a in actions if a and a[0] == "inserted")
    skipped = sum(1 for a in actions if a and a[0] in {"skipped", "unchanged", "updated"})
    return inserted, skipped


def _retain_storage_after_durable_batch(
    conn: Any,
    payload: list[dict[str, Any]],
    *,
    growth_bytes: int,
    growth_by_relation: dict[str, int] | None = None,
    writer_fence_already_held: bool,
    retention_unit_key: str = "adhoc",
) -> dict[str, Any] | None:
    """Compensate a durable PNCP batch when rolling retention is enabled.

    The incremental entrypoint already holds the canonical PostgreSQL writer
    fence. Running inside that serial domain avoids deadlocking by attempting
    to acquire the same fence on this connection. The hook is after commit:
    shortfall is persisted as degraded evidence and never raises into ingest,
    so a durable batch is not replayed merely because cleanup failed.
    """

    if os.getenv("STORAGE_RETENTION_ENABLED", "0") != "1" or not payload:
        return None

    from scripts.ops.storage_retention import (
        DEFAULT_FILE_ROOTS,
        DEFAULT_RETENTION_LOCK_PATH,
        FilePolicy,
        run_retention,
    )

    apply = os.getenv("STORAGE_RETENTION_APPLY", "0") == "1"
    transport_bytes = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if growth_bytes <= 0:
        return {"status": "NO_PHYSICAL_GROWTH", "transport_bytes": transport_bytes, "growth_bytes": 0}
    batch_key = _retention_batch_key(payload, retention_unit_key)
    growth_by_relation = dict(growth_by_relation or {})
    if apply:
        try:
            claim_state, claim_token, previous_report = _claim_retention_batch(
                conn,
                batch_key=batch_key,
                unit_key=retention_unit_key,
                transport_bytes=transport_bytes,
                growth_bytes=growth_bytes,
            )
        except Exception as exc:  # ledger absence/error must be visible and never permit untracked deletion
            result = {
                "status": "RETENTION_ERROR_AFTER_COMMIT",
                "batch_key": batch_key,
                "transport_bytes": transport_bytes,
                "growth_bytes": growth_bytes,
                "error_type": type(exc).__name__,
                "error": f"ledger claim failed: {exc}",
            }
            logger.exception("storage retention ledger claim failed: %s", result)
            return result
        if claim_state != "CLAIMED_NEW":
            replay = {
                "status": claim_state,
                "batch_key": batch_key,
                "retention_unit_key": retention_unit_key,
                "transport_bytes": transport_bytes,
                "growth_bytes": growth_bytes,
                "growth_by_relation": growth_by_relation,
            }
            if previous_report:
                replay["previous_report"] = previous_report
            return replay
        if claim_token is None:
            return {
                "status": "RETENTION_ERROR_AFTER_COMMIT",
                "batch_key": batch_key,
                "retention_unit_key": retention_unit_key,
                "transport_bytes": transport_bytes,
                "growth_bytes": growth_bytes,
                "error_type": "ClaimOwnershipError",
                "error": "new retention claim did not return an owner token",
            }
    else:
        claim_token = None

    try:
        configured_roots = os.getenv("STORAGE_RETENTION_FILE_ROOTS", "")
        roots = tuple(
            Path(item) for item in configured_roots.split(os.pathsep) if item
        ) or DEFAULT_FILE_ROOTS
        existing_roots = tuple(root for root in roots if root.exists())
        min_age = timedelta(hours=float(os.getenv("STORAGE_RETENTION_MIN_AGE_HOURS", "24")))
        history_min_age = timedelta(
            days=float(os.getenv("STORAGE_RETENTION_HISTORY_MIN_AGE_DAYS", "30"))
        )
        safety_factor = float(os.getenv("STORAGE_RETENTION_SAFETY_FACTOR", "1.25"))
        minimum_free_bytes = int(
            os.getenv(
                "STORAGE_RETENTION_MINIMUM_FREE_BYTES",
                os.getenv("STORAGE_RETENTION_LOW_FREE_BYTES", "0"),
            )
        )
        space_raw = os.getenv("STORAGE_RETENTION_SPACE_PATH", "")
        space_path = Path(space_raw) if space_raw else None
        prune_history = os.getenv("STORAGE_RETENTION_PRUNE_HISTORY", "0") == "1"
        allow_canonical_purge = os.getenv("STORAGE_RETENTION_ALLOW_CANONICAL_PURGE", "0") == "1"
        if apply and space_path is None:
            raise ValueError("STORAGE_RETENTION_SPACE_PATH is required when STORAGE_RETENTION_APPLY=1")
        canonical_growth = int(growth_by_relation.get("pncp_supplier_contracts", 0)) + int(
            growth_by_relation.get("contract_role_links", 0)
        )
        history_growth = int(growth_by_relation.get("contract_version_history", 0))
        # Backwards-compatible callers without a relation map treat the growth
        # as canonical, which is the only expected writer surface.
        if not growth_by_relation:
            canonical_growth = growth_bytes
        canonical_required = int(canonical_growth * safety_factor + 0.999999)
        history_required = int(history_growth * safety_factor + 0.999999)
        if not (prune_history or allow_canonical_purge):
            # Without a relation-pruning opt-in there is no old data to trade
            # for the growth: deleting rows would not raise `df` anyway. The
            # only actionable obligation is the physical watermark, which the
            # pre-mutation preflight also enforces. Requiring growth matching
            # here would mark every growing batch DEGRADED and fail the run.
            canonical_required = 0
            history_required = 0
            if space_path is not None and minimum_free_bytes > 0:
                from scripts.ops.storage_retention import filesystem_free_bytes

                free_now = filesystem_free_bytes(space_path)
                if free_now >= minimum_free_bytes:
                    result = {
                        "status": "WATERMARK_MET",
                        "dry_run": not apply,
                        "filesystem_free_before": free_now,
                        "minimum_free_bytes": minimum_free_bytes,
                        "filesystem_freed_bytes": 0,
                        "relation_reusable_bytes": 0,
                        "canonical_reusable_bytes": 0,
                        "transport_bytes": transport_bytes,
                        "growth_bytes": growth_bytes,
                        "growth_by_relation": growth_by_relation,
                        "batch_key": batch_key,
                        "retention_unit_key": retention_unit_key,
                    }
                    logger.info("storage_retention=%s", json.dumps(result, ensure_ascii=False, default=str))
                    if apply and claim_token is not None:
                        try:
                            _complete_retention_batch(conn, batch_key, claim_token, result)
                        except Exception as exc:  # nothing was deleted; keep ingest unaffected
                            logger.exception(
                                "could not finalize storage retention ledger batch=%s: %s", batch_key, exc
                            )
                    return result
        report = run_retention(
            target_bytes=growth_bytes,
            policy=FilePolicy(
                roots=existing_roots,
                min_age=min_age,
                protect_newest=int(os.getenv("STORAGE_RETENTION_PROTECT_NEWEST", "1")),
            ),
            apply=apply,
            history_connection=conn if (prune_history or allow_canonical_purge) else None,
            history_min_age=history_min_age,
            history_batch_rows=int(os.getenv("STORAGE_RETENTION_HISTORY_BATCH_ROWS", "1000")),
            history_max_rows=int(os.getenv("STORAGE_RETENTION_HISTORY_MAX_ROWS", "100000")),
            allow_canonical_purge=allow_canonical_purge,
            canonical_hot_horizon=timedelta(
                days=float(os.getenv("STORAGE_RETENTION_CANONICAL_HOT_HORIZON_DAYS", "730"))
            ),
            canonical_batch_rows=int(os.getenv("STORAGE_RETENTION_CANONICAL_BATCH_ROWS", "1000")),
            canonical_max_rows=int(os.getenv("STORAGE_RETENTION_CANONICAL_MAX_ROWS", "100000")),
            canonical_required_bytes=canonical_required,
            history_required_bytes=history_required,
            lock_dir=Path(
                os.getenv("STORAGE_RETENTION_LOCK_PATH", str(DEFAULT_RETENTION_LOCK_PATH))
            ),
            space_path=space_path,
            minimum_free_bytes=minimum_free_bytes,
            safety_factor=safety_factor,
            max_reclaim_bytes=int(os.getenv("STORAGE_RETENTION_MAX_RECLAIM_BYTES", str(20 * 1024**3))),
            writer_fence_already_held=writer_fence_already_held,
        )
        result = report.to_dict()
        result["transport_bytes"] = transport_bytes
        result["growth_bytes"] = growth_bytes
        result["growth_by_relation"] = growth_by_relation
        result["batch_key"] = batch_key
        result["retention_unit_key"] = retention_unit_key
        if apply and report.status not in {"SATISFIED", "SATISFIED_REUSABLE"}:
            logger.error("storage retention physical shortfall after durable batch: %s", result)
        else:
            logger.info("storage_retention=%s", json.dumps(result, ensure_ascii=False, default=str))
        if apply:
            try:
                _complete_retention_batch(conn, batch_key, claim_token, result)
            except Exception as exc:  # deletion is already complete; never repeat it
                logger.exception("could not finalize storage retention ledger batch=%s: %s", batch_key, exc)
        return result
    except Exception as exc:  # noqa: BLE001 -- post-commit cleanup must not trigger ingest replay
        result = {
            "status": "RETENTION_ERROR_AFTER_COMMIT",
            "transport_bytes": transport_bytes,
            "growth_bytes": growth_bytes,
            "growth_by_relation": growth_by_relation,
            "batch_key": batch_key,
            "retention_unit_key": retention_unit_key,
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        logger.exception("storage retention failed after durable batch: %s", result)
        if apply:
            try:
                _complete_retention_batch(conn, batch_key, claim_token, result)
            except Exception as ledger_exc:
                logger.exception("could not persist storage retention error batch=%s: %s", batch_key, ledger_exc)
        return result


def _build_path_proof(
    *,
    days: int,
    planned_windows: int,
    status: str,
    totals: dict[str, Any],
    windows: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Optional path_proof block — never upgrades pilot status to success."""
    windows_ok = int(totals.get("windows_ok") or 0)
    windows_failed = int(totals.get("windows_failed") or 0)
    windows_partial = int(totals.get("windows_partial") or 0)
    page_errors = int(totals.get("page_errors") or 0)

    completed = [w for w in windows if w.get("status") == "completed"]
    single_clean = (
        windows_ok >= 1
        and windows_failed == 0
        and windows_partial == 0
        and page_errors == 0
        and len(completed) >= 1
    )

    if days <= 1:
        return {
            "status": status if status in {"success", "partial", "failed"} else "partial",
            "days": days,
            "planned_windows": planned_windows,
            "totals": {
                k: totals.get(k)
                for k in (
                    "fetched",
                    "transformed",
                    "inserted",
                    "skipped",
                    "pages",
                    "page_errors",
                    "windows_ok",
                    "windows_partial",
                    "windows_failed",
                    "windows_skipped_resume",
                )
            },
            "note": "days<=1 run is path-level evidence only unless planned_windows fully covered",
        }

    if single_clean and status != "success":
        first = completed[0]
        return {
            "status": "success",
            "days": CONTRACTS_WINDOW_DAYS if CONTRACTS_WINDOW_DAYS <= days else days,
            "window": first.get("window_key"),
            "totals": {
                "fetched": totals.get("fetched"),
                "transformed": totals.get("transformed"),
                "inserted": totals.get("inserted"),
                "skipped": totals.get("skipped"),
                "pages": totals.get("pages"),
                "page_errors": totals.get("page_errors"),
                "windows_ok": windows_ok,
                "windows_failed": windows_failed,
            },
            "note": (
                "At least one clean window completed; this is path_proof only — "
                "full pilot status remains partial until planned coverage is met"
            ),
        }
    return None


def _p6_checkpoint_coherent(
    windows: list[dict[str, Any]],
    completed_windows: list[str] | None,
) -> bool:
    """True iff every windows[].status==completed key is in checkpoint set."""
    ckpt = {str(x) for x in (completed_windows or [])}
    claimed = {
        str(w.get("window_key"))
        for w in windows
        if isinstance(w, dict) and w.get("status") == "completed" and w.get("window_key")
    }
    return claimed.issubset(ckpt)


def seal_pilot_artifact(
    *,
    days: int,
    checkpoint_dir: str | None = None,
    output_json: str,
    run_id: str | None = None,
    windows_detail: list[dict[str, Any]] | None = None,
    totals_override: dict[str, Any] | None = None,
    path_proof_override: dict[str, Any] | None = None,
    db_snapshot: dict[str, Any] | None = None,
    allow_cross_run_resume: bool = True,
    sync_completed_windows: bool = True,
) -> dict[str, Any]:
    """Machine-seal a terminal pilot artifact with run_id + evidence (no network).

    When ``sync_completed_windows`` is True, every windows entry with
    status=completed is written into the checkpoint ``completed_windows`` set
    so path_proof.window cannot diverge from the checkpoint snapshot.

    Sealed path_proof is an **attestation** of prior live totals, not a new crawl.
    Never invents success for full 90d when planned coverage is incomplete.
    """
    from scripts.crawl.run_evidence import sha256_json

    started = datetime.now(UTC)
    mode = "full"
    today = utc_today()
    start, closed_through, range_end_exclusive = closed_crawl_range(today, days)
    planned_windows = count_planned_windows(start, range_end_exclusive, CONTRACTS_WINDOW_DAYS)
    run_id = run_id or new_run_id(prefix="contracts-seal")

    ckpt_dir = _configure_checkpoint_dir(checkpoint_dir)
    checkpoint_path = str(Path(ckpt_dir) / f"contracts_{mode}.json")
    checkpoint = load_checkpoint(mode)

    totals = {
        "fetched": 0,
        "transformed": 0,
        "inserted": 0,
        "skipped": 0,
        "pages": 0,
        "page_errors": 0,
        "windows_ok": 0,
        "windows_partial": 0,
        "windows_failed": 0,
        "windows_skipped_resume": 0,
    }
    windows: list[dict[str, Any]] = []

    if windows_detail is not None:
        windows = list(windows_detail)
        for w in windows:
            st = w.get("status")
            if st == "completed":
                totals["windows_ok"] += 1
            elif st == "skipped_resume":
                totals["windows_skipped_resume"] += 1
            elif st in {"partial_or_failed", "failed"}:
                totals["windows_failed"] += 1
            elif st == "partial":
                totals["windows_partial"] += 1
        if totals_override:
            for k, v in totals_override.items():
                if k.startswith("windows_"):
                    continue
                totals[k] = v
    else:
        for wk in checkpoint.completed_windows or []:
            windows.append(
                {
                    "window_key": wk,
                    "status": "skipped_resume",
                    "records_fetched": 0,
                }
            )
            totals["windows_skipped_resume"] += 1
        if totals_override:
            totals.update(totals_override)

    # Materialize completed window keys into the checkpoint snapshot (no invent
    # of new live work — only aligns attestation with claimed windows).
    if sync_completed_windows:
        completed_keys = [
            str(w.get("window_key"))
            for w in windows
            if isinstance(w, dict) and w.get("status") == "completed" and w.get("window_key")
        ]
        # For isolated seal dirs, replace with exact claimed set so live path
        # and embedded snapshot cannot diverge from windows[].
        if completed_keys:
            checkpoint.completed_windows = list(dict.fromkeys(completed_keys))
            checkpoint.total_windows_completed = len(checkpoint.completed_windows)
            if totals.get("transformed"):
                checkpoint.total_contracts_fetched = int(totals["transformed"])

    previous_run_ids = _apply_run_id_to_checkpoint(
        checkpoint,
        run_id,
        allow_cross_run_resume=allow_cross_run_resume,
    )
    # Fresh seal of an isolated dir is not a foreign resume of another pilot's work
    if not previous_run_ids:
        meta = dict(checkpoint.meta or {})
        meta["foreign_resume"] = False
        checkpoint.meta = meta
    save_checkpoint(checkpoint)

    status = evaluate_pilot_status(
        totals,
        planned_windows=planned_windows,
        require_full_coverage=True,
    )
    p6 = _p6_checkpoint_coherent(windows, checkpoint.completed_windows)
    criteria = {
        "P1_run_status": status == "success",
        "P2_date_span": bool(db_snapshot and db_snapshot.get("min_data_publicacao")),
        "P3_monthly": bool(db_snapshot and db_snapshot.get("monthly")),
        "P5_no_residual_page_errors": (
            totals["page_errors"] == 0
            and totals["windows_failed"] == 0
            and totals["windows_partial"] == 0
        ),
        "P6_checkpoint_coherent": p6,
        "P7_sample_fields": int((db_snapshot or {}).get("sample_populated_n20") or 0) >= 20
        or int((db_snapshot or {}).get("pncp_supplier_contracts_count") or 0) >= 20,
        "P8_full_window_coverage": (
            planned_windows > 0
            and (totals["windows_ok"] + totals["windows_skipped_resume"]) >= planned_windows
            and totals["windows_failed"] == 0
            and totals["windows_partial"] == 0
        ),
    }
    go_label, go_reason = evaluate_go_no_go(status, criteria, days=days, min_days_for_3y=CONTRACTS_FULL_DAYS)

    path_proof = path_proof_override
    if path_proof is None:
        path_proof = _build_path_proof(
            days=days,
            planned_windows=planned_windows,
            status=status,
            totals=totals,
            windows=windows,
        )
    if isinstance(path_proof, dict):
        path_proof = dict(path_proof)
        path_proof["run_id"] = run_id
        path_proof["attestation"] = True
        path_proof["attestation_note"] = (
            "Totals from prior live crawl; this seal binds run_id + checkpoint "
            "snapshot without re-fetching the PNCP API."
        )
        # Ensure path window matches a completed key in checkpoint
        wk = path_proof.get("window")
        if not wk and windows:
            for w in windows:
                if w.get("status") == "completed" and w.get("window_key"):
                    path_proof["window"] = w["window_key"]
                    break
        if path_proof.get("window") and str(path_proof["window"]) not in {
            str(x) for x in (checkpoint.completed_windows or [])
        }:
            raise ValueError(
                f"path_proof.window {path_proof.get('window')!r} missing from "
                f"checkpoint after sync: {checkpoint.completed_windows}"
            )

    completed_at = datetime.now(UTC)
    git = get_git_meta()
    report: dict[str, Any] = {
        "pilot": "k3.2-pncp-90d",
        "campaign": "NEXT-30D",
        "run_id": run_id,
        "previous_run_ids": previous_run_ids,
        "mode": mode,
        "days": days,
        "window_days": CONTRACTS_WINDOW_DAYS,
        "planned_windows": planned_windows,
        "range_start": start.isoformat(),
        "range_end": closed_through.isoformat(),
        "window_boundary": "closed_through_d_minus_1",
        "started_at": started.isoformat(),
        "completed_at": completed_at.isoformat(),
        "duration_seconds": round((completed_at - started).total_seconds(), 3),
        "checkpoint_path": checkpoint_path,
        "windows": windows,
        "totals": totals,
        "status": status,
        "errors": [],
        "criteria": criteria,
        "go_no_go_3y": go_label,
        "go_no_go_reason": go_reason,
        "checkpoint": checkpoint.to_dict(),
        "git_sha": git.get("git_sha"),
        "git_branch": git.get("git_branch"),
        "sealed": True,
        "seal_note": (
            "Machine-sealed terminal artifact via seal_pilot_artifact "
            "(no network). Attests prior live totals; not a substitute for "
            "full live 90d crawl. duration_seconds is seal time only."
        ),
        "claims_allowed": [
            "Resumable pilot runner exists; partial windows are not marked complete",
            "Artifact sealed with run_id and evidence hashes",
        ],
        "claims_forbidden": [
            "Full 90-day national pilot completed" if status != "success" else "Unsupervised 3y without re-validation",
            "GO for unsupervised 3-year backfill" if go_label != "GO" else "Skip re-check after schema changes",
            "CONTRATOS_95",
            "Seal duration equals live crawl duration",
            "Seal re-fetched PNCP pages",
        ],
    }
    if db_snapshot:
        report["db"] = db_snapshot
    if path_proof is not None and path_proof.get("status") == "success":
        if int(totals.get("windows_ok") or 0) >= 1 and p6:
            report["path_proof"] = path_proof
            report["claims_allowed"].append(
                "path_proof attestation: window present in checkpoint snapshot "
                "for this seal run_id; totals from prior live execution "
                "(not re-fetched during seal)"
            )
        # else drop incoherent path_proof

    ckpt_dict = checkpoint.to_dict()
    evidence = build_run_evidence(
        run_id=run_id,
        git_sha=git.get("git_sha"),
        git_branch=git.get("git_branch"),
        started_at=report["started_at"],
        completed_at=report["completed_at"],
        command="scripts/crawl/run_contracts_90d_pilot.py:seal_pilot_artifact",
        args={
            "days": days,
            "checkpoint_dir": ckpt_dir,
            "sealed": True,
            "sync_completed_windows": sync_completed_windows,
        },
        checkpoint_path=checkpoint_path,
        checkpoint_hash=sha256_file(checkpoint_path),
        output_path=output_json,
        status=status,
        errors=[],
        criteria=criteria,
        claims_allowed=report["claims_allowed"],
        claims_forbidden=report["claims_forbidden"],
        counts_after=dict(totals),
        previous_run_ids=previous_run_ids,
        checkpoint_content_sha256=sha256_json(ckpt_dict),
    )
    report["evidence"] = evidence
    report["checkpoint"] = ckpt_dict

    out = Path(output_json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    report["evidence"]["output_hash"] = sha256_file(out)
    out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")

    if report.get("path_proof") and int(totals.get("windows_ok") or 0) >= 1:
        assert_proof_run_coherence(report, verify_live_checkpoint_file=True)
    elif report.get("status") != "running":
        if not report.get("run_id"):
            raise ValueError("sealed report missing run_id")
        if not (report.get("evidence") or {}).get("checkpoint_hash"):
            raise ValueError("sealed report missing evidence.checkpoint_hash")
    return report


def run_pilot(
    dsn: str,
    *,
    days: int = CONTRACTS_FULL_DAYS,
    window_days: int = CONTRACTS_WINDOW_DAYS,
    output_json: str | None = None,
    dry_run: bool = False,
    checkpoint_dir: str | None = None,
    run_id: str | None = None,
    logical_job_id: str | None = None,
    campaign_id: str | None = None,
    query_kind: str = "publication",
    writer_fence_already_held: bool = False,
) -> dict[str, Any]:
    if window_days < 1:
        raise ValueError("window_days must be >= 1")
    started = datetime.now(UTC)
    mode = "full"
    today = utc_today()
    start, closed_through, range_end_exclusive = closed_crawl_range(today, days)
    if query_kind not in {"publication", "update"}:
        raise ValueError(f"unsupported contracts query_kind={query_kind!r}")
    planned_windows = count_planned_windows(start, range_end_exclusive, window_days)
    run_id = run_id or new_run_id(prefix="contracts-90d")

    ckpt_dir = _configure_checkpoint_dir(checkpoint_dir)
    checkpoint_path = str(Path(ckpt_dir) / f"contracts_{mode}.json")
    checkpoint = load_checkpoint(mode)
    previous_run_ids = _apply_run_id_to_checkpoint(
        checkpoint,
        run_id,
        logical_job_id=logical_job_id,
        campaign_id=campaign_id,
        incremental_days=int(days) if logical_job_id or os.getenv("CONTRACTS_INCREMENTAL_MODE") == "1" else None,
    )
    existing_query_kind = (checkpoint.meta or {}).get("query_kind")
    if existing_query_kind and existing_query_kind != query_kind:
        raise ValueError(
            f"checkpoint query_kind mismatch existing={existing_query_kind!r} requested={query_kind!r}; "
            "archive and reset checkpoint before changing PNCP endpoint semantics"
        )
    # Legacy windows remain as audit history. The #458 boundary change produces
    # a different closed-window key, so they cannot suppress the first update
    # crawl. An explicit conflicting query_kind still fails closed above.
    checkpoint.meta["query_kind"] = query_kind
    checkpoint.meta["window_boundary"] = "closed_through_d_minus_1"
    save_checkpoint(checkpoint)

    # Reset counters for this pilot run report but KEEP completed_windows for resume
    report: dict[str, Any] = {
        "pilot": "k3.2-pncp-90d",
        "campaign": "NEXT-30D",
        "run_id": run_id,
        "previous_run_ids": previous_run_ids,
        "mode": mode,
        "days": days,
        "window_days": window_days,
        "query_kind": query_kind,
        "window_boundary": "closed_through_d_minus_1",
        "planned_windows": planned_windows,
        "range_start": start.isoformat(),
        "range_end": closed_through.isoformat(),
        "range_end_exclusive": range_end_exclusive.isoformat(),
        "started_at": started.isoformat(),
        "checkpoint_path": checkpoint_path,
        "windows": [],
        "totals": {
            "fetched": 0,
            "transformed": 0,
            "inserted": 0,
            "skipped": 0,
            "pages": 0,
            "page_attempts": 0,
            "page_retries": 0,
            "pages_reprocessed": 0,
            "page_errors": 0,
            "window_retries": 0,
            "windows_ok": 0,
            "windows_partial": 0,
            "windows_failed": 0,
            "windows_skipped_resume": 0,
            "windows_deferred_source_outage": 0,
        },
        "source_outage": {
            "tripped": False,
            "threshold_windows": _SOURCE_OUTAGE_WINDOWS,
        },
        "status": "running",
        "errors": [],
        "window_retry_events": [],
        "storage_retention_events": [],
    }

    conn = None if dry_run else psycopg2.connect(dsn)
    if conn is not None:
        conn.autocommit = False

    window_retry_counts: dict[str, int] = {}
    outage_streak = 0
    try:
        cur_date = start
        while cur_date < today:
            # Half-open planning range [start, today): never checkpoint the open
            # current day as complete. This is the root boundary contract for #458.
            window_end = min(cur_date + timedelta(days=window_days - 1), closed_through)
            window_key = f"{_fmt(cur_date)}_{_fmt(window_end)}"
            data_ini, data_fim = _fmt(cur_date), _fmt(window_end)
            w_started = time.time()

            if window_key in checkpoint.completed_windows:
                logger.info("SKIP completed window %s", window_key)
                report["totals"]["windows_skipped_resume"] += 1
                report["windows"].append(
                    {
                        "window_key": window_key,
                        "status": "skipped_resume",
                        "records_fetched": 0,
                    }
                )
                cur_date = window_end + timedelta(days=1)
                continue

            checkpoint.current_window_start = data_ini
            old_progress = dict((checkpoint.meta or {}).get("in_progress_window") or {})
            old_last_page = (
                int(old_progress.get("last_page_committed") or 0)
                if old_progress.get("window_key") == window_key
                else 0
            )
            checkpoint.meta["in_progress_window"] = {
                "window_key": window_key,
                "last_page_committed": 0,
                "restart_from_page": 1,
                "previous_last_page_committed": old_last_page,
                "resume_policy": "replay_from_page_1_unstable_upstream_order",
            }
            save_checkpoint(checkpoint)

            page = 1
            window_records_raw: list[dict] = []
            window_errors: list[str] = []
            window_pages = 0
            window_inserted = 0
            window_skipped = 0
            window_transformed = 0
            window_raw_fetched = 0

            pages_exhausted = False
            last_total_pages = 0
            first_total_registros: int | None = None
            last_total_registros: int | None = None
            pagination = PaginationReconcile()
            retry_telemetry: list[dict[str, Any]] = []
            failure_classifications: list[dict[str, Any]] = []
            print(f"WINDOW_START {window_key}", flush=True)
            while page <= CONTRACTS_MAX_PAGES:
                before_attempts = len(retry_telemetry)
                result = _fetch_page_with_retry(
                    data_ini,
                    data_fim,
                    page,
                    run_id=run_id,
                    query_kind=query_kind,
                    telemetry=retry_telemetry,
                )
                used_attempts = len(retry_telemetry) - before_attempts
                report["totals"]["page_attempts"] += used_attempts
                report["totals"]["page_retries"] += max(0, used_attempts - 1)
                if result.is_failure:
                    msg = f"Page {page}: [{result.status.value}] {result.error_message}"
                    window_errors.append(msg)
                    logger.warning("Window %s %s", window_key, msg)
                    print(f"WINDOW_ERR {window_key} {msg}", flush=True)
                    report["totals"]["page_errors"] += 1
                    classification = classify_page_failure(result)
                    if classification:
                        failure_classifications.append(
                            {"page": page, "error": msg, **classification}
                        )
                    break

                if result.is_zero:
                    pages_exhausted = True
                    break

                last_total_pages = int(result.total_pages or 0)
                page_total = result.total_records
                if page_total is not None:
                    page_total_int = int(page_total)
                    if first_total_registros is None:
                        first_total_registros = page_total_int
                    last_total_registros = page_total_int
                pagination.observe_page(
                    total_registros=result.total_records,
                    total_paginas=result.total_pages,
                    items=result.items,
                    page=page,
                )
                window_records_raw.extend(result.items)
                window_raw_fetched += len(result.items)
                window_pages += 1
                report["totals"]["pages"] += 1
                if page <= old_last_page:
                    report["totals"]["pages_reprocessed"] += 1
                if page == 1 or page % 10 == 0:
                    print(
                        f"PAGE {window_key} p={page}/{last_total_pages} "
                        f"batch={len(result.items)} ins_total={report['totals']['inserted']}",
                        flush=True,
                    )

                # Transform + upsert incrementally every UPSERT_BATCH raw pages worth
                if len(window_records_raw) >= UPSERT_BATCH or page >= result.total_pages:
                    rows = transform(window_records_raw)
                    window_transformed += len(rows)
                    report["totals"]["fetched"] += len(window_records_raw)
                    report["totals"]["transformed"] += len(rows)
                    if not dry_run and conn is not None:
                        # batch further if needed
                        for i in range(0, len(rows), UPSERT_BATCH):
                            chunk = rows[i : i + UPSERT_BATCH]
                            try:
                                ins, sk = _upsert_batch(
                                    conn,
                                    chunk,
                                    writer_fence_already_held=writer_fence_already_held,
                                    retention_events=report["storage_retention_events"],
                                    retention_unit_key=f"{run_id}:{window_key}:page:{page}:chunk:{i // UPSERT_BATCH}",
                                )
                                window_inserted += ins
                                window_skipped += sk
                                report["totals"]["inserted"] += ins
                                report["totals"]["skipped"] += sk
                                pagination.record_persisted(ins + sk)
                            except Exception as e:
                                _note_storage_refusal(report, e)
                                err = f"upsert failed window={window_key} page~{page}: {e}"
                                logger.exception(err)
                                window_errors.append(err)
                                report["errors"].append(err)
                                break
                    window_records_raw = []
                    if window_errors:
                        break

                # Page checkpoint is committed only after its transformed rows
                # have been durably upserted (or in dry-run). On restart we replay
                # from page 1 because PNCP does not guarantee stable page ordering.
                if not window_records_raw:
                    checkpoint.meta["in_progress_window"] = {
                        "window_key": window_key,
                        "last_page_committed": page,
                        "pages_committed": window_pages,
                        "restart_from_page": 1,
                        "previous_last_page_committed": old_last_page,
                        "resume_policy": "replay_from_page_1_unstable_upstream_order",
                    }
                    _apply_run_id_to_checkpoint(checkpoint, run_id)
                    save_checkpoint(checkpoint)

                if page >= result.total_pages:
                    pages_exhausted = True
                    break
                page += 1
                time.sleep(CONTRACTS_REQUEST_DELAY)
            else:
                # while-else: loop ended because page > MAX without exhausting pages
                # (predicate applied below via evaluate_window_completion)
                pass

            # Flush any remainder not yet upserted (e.g. last partial batch)
            if window_records_raw and not window_errors:
                rows = transform(window_records_raw)
                window_transformed += len(rows)
                report["totals"]["fetched"] += len(window_records_raw)
                report["totals"]["transformed"] += len(rows)
                if not dry_run and conn is not None:
                    for i in range(0, len(rows), UPSERT_BATCH):
                        chunk = rows[i : i + UPSERT_BATCH]
                        try:
                            ins, sk = _upsert_batch(
                                conn,
                                chunk,
                                writer_fence_already_held=writer_fence_already_held,
                                retention_events=report["storage_retention_events"],
                                retention_unit_key=f"{run_id}:{window_key}:flush:{i // UPSERT_BATCH}",
                            )
                            window_inserted += ins
                            window_skipped += sk
                            report["totals"]["inserted"] += ins
                            report["totals"]["skipped"] += sk
                            pagination.record_persisted(ins + sk)
                        except Exception as e:
                            _note_storage_refusal(report, e)
                            err = f"upsert failed window={window_key} flush: {e}"
                            logger.exception(err)
                            window_errors.append(err)
                            report["errors"].append(err)
                            break
                window_records_raw = []

            pagination.mark_first_pass_complete()
            persist_failed = any("upsert failed" in err for err in window_errors)
            timed_out = any(error_indicates_timeout(err) for err in window_errors)
            first_pass = pagination.finish(
                pass_count=1,
                timeout=timed_out,
                checkpoint_committed=True,
                persistence_failed=persist_failed,
                state_committed=True,
                elapsed_seconds=time.time() - w_started,
                reconcile_counts=False,
            )
            tail_pass_count = 1
            if first_pass.allows_tail_pass and not window_errors:
                for tail_page in tail_page_numbers(
                    first_total_paginas=pagination.first_total_paginas,
                    last_total_paginas=pagination.last_total_paginas,
                ):
                    before_attempts = len(retry_telemetry)
                    tail_result = _fetch_page_with_retry(
                        data_ini,
                        data_fim,
                        tail_page,
                        run_id=run_id,
                        query_kind=query_kind,
                        telemetry=retry_telemetry,
                    )
                    used_attempts = len(retry_telemetry) - before_attempts
                    report["totals"]["page_attempts"] += used_attempts
                    report["totals"]["page_retries"] += max(0, used_attempts - 1)
                    if tail_result.is_failure or tail_result.is_zero:
                        if tail_result.is_failure:
                            msg = (
                                f"Tail page {tail_page}: [{tail_result.status.value}] "
                                f"{tail_result.error_message}"
                            )
                            window_errors.append(msg)
                            report["errors"].append(msg)
                            report["totals"]["page_errors"] += 1
                            classification = classify_page_failure(tail_result)
                            if classification:
                                failure_classifications.append(
                                    {
                                        "page": tail_page,
                                        "error": msg,
                                        **classification,
                                    }
                                )
                        else:
                            msg = (
                                "source_population_drift:tail_page_became_empty:"
                                f"page={tail_page}"
                            )
                            window_errors.append(msg)
                            report["errors"].append(msg)
                            failure_classifications.append(
                                {"page": tail_page, "error": msg, **classify_incident_error_text(msg)}
                            )
                        break
                    pagination.observe_tail_page(
                        total_registros=tail_result.total_records,
                        total_paginas=tail_result.total_pages,
                        items=tail_result.items,
                        page=tail_page,
                    )
                    last_total_pages = int(tail_result.total_pages or last_total_pages)
                    if tail_result.total_records is not None:
                        last_total_registros = int(tail_result.total_records)
                    tail_rows = transform(list(tail_result.items))
                    window_transformed += len(tail_rows)
                    report["totals"]["fetched"] += len(tail_result.items)
                    report["totals"]["transformed"] += len(tail_rows)
                    window_raw_fetched += len(tail_result.items)
                    if not dry_run and conn is not None and tail_rows:
                        try:
                            ins, sk = _upsert_batch(
                                conn,
                                tail_rows,
                                writer_fence_already_held=writer_fence_already_held,
                                retention_events=report["storage_retention_events"],
                                retention_unit_key=f"{run_id}:{window_key}:tail:{tail_page}",
                            )
                            window_inserted += ins
                            window_skipped += sk
                            report["totals"]["inserted"] += ins
                            report["totals"]["skipped"] += sk
                            pagination.record_persisted(ins + sk)
                        except Exception as exc:  # noqa: BLE001
                            _note_storage_refusal(report, exc)
                            err = f"upsert failed window={window_key} tail page~{tail_page}: {exc}"
                            logger.exception(err)
                            window_errors.append(err)
                            report["errors"].append(err)
                            persist_failed = True
                            break
                tail_pass_count = 2
            if window_raw_fetched > 0 and window_transformed == 0:
                err = (
                    f"local_transform_corruption window={window_key}: "
                    f"raw_fetched={window_raw_fetched} transformed=0"
                )
                window_errors.append(err)
                report["errors"].append(err)
                failure_classifications.append(
                    {"error": err, **classify_incident_error_text(err)}
                )
            persist_failed = persist_failed or any("upsert failed" in err for err in window_errors)
            fully_ok, window_errors = evaluate_window_completion(
                window_errors,
                pages_exhausted=pages_exhausted,
                last_total_pages=last_total_pages,
                page=page,
                max_pages=CONTRACTS_MAX_PAGES,
                first_total_registros=first_total_registros,
                last_total_registros=last_total_registros,
                first_total_paginas=pagination.first_total_paginas,
                last_total_paginas=pagination.last_total_paginas,
                seen_ids=pagination.seen_ids - pagination.tail_ids,
                tail_ids=pagination.tail_ids,
                totals_sequence=pagination.totals_sequence,
                page_id_sequences=pagination.page_id_sequences,
                pass_count=tail_pass_count,
                persisted=pagination.persisted if not dry_run else None,
                fetched=pagination.fetched if not dry_run else None,
                rejected=pagination.rejected,
                timeout=timed_out,
                checkpoint_committed=True,
                persistence_failed=persist_failed,
                state_committed=True,
                elapsed_seconds=time.time() - w_started,
                unique_ids=len(pagination.seen_ids),
            )
            if not fully_ok and any("Hit CONTRACTS_MAX_PAGES" in e for e in window_errors):
                report["totals"]["page_errors"] += 1
            for error in window_errors:
                if "local_persistence_reconciliation" in error:
                    failure_classifications.append(
                        {"error": error, **classify_incident_error_text(error)}
                    )
            elapsed = round(time.time() - w_started, 1)
            drift_report = pagination.finish(
                pass_count=tail_pass_count,
                timeout=timed_out,
                checkpoint_committed=True,
                persistence_failed=persist_failed,
                state_committed=fully_ok,
                elapsed_seconds=elapsed,
                reconcile_counts=not dry_run,
            ).to_dict()
            drift_artifact_ok = bool(drift_report.get("ok")) and (
                dry_run or bool(drift_report.get("counts_reconciled"))
            )
            if fully_ok and not drift_artifact_ok:
                err = (
                    "local_persistence_reconciliation: completion predicate and "
                    f"artifact disagree status={drift_report.get('status')} "
                    f"decision={drift_report.get('decision')}"
                )
                window_errors.append(err)
                report["errors"].append(err)
                failure_classifications.append(
                    {"error": err, **classify_incident_error_text(err)}
                )
                fully_ok = False
            retries_used = int(window_retry_counts.get(window_key) or 0)
            if not fully_ok and should_replay_mutable_window(
                window_errors,
                pages_exhausted=pages_exhausted,
                persistence_failed=persist_failed,
                retries_used=retries_used,
                max_retries=_WINDOW_RETRY_MAX,
            ):
                retry_number = retries_used + 1
                window_retry_counts[window_key] = retry_number
                report["totals"]["window_retries"] += 1
                retry_event = {
                    "window_key": window_key,
                    "retry_number": retry_number,
                    "max_retries": _WINDOW_RETRY_MAX,
                    "delay_seconds": _WINDOW_RETRY_DELAY_SECONDS,
                    "pages": window_pages,
                    "transformed": window_transformed,
                    "errors": window_errors[:5],
                    "population_drift": drift_report,
                }
                report["window_retry_events"].append(retry_event)
                checkpoint.last_error = "; ".join(window_errors[:3])
                _apply_run_id_to_checkpoint(checkpoint, run_id)
                save_checkpoint(checkpoint)
                logger.warning(
                    "Window %s will replay from page 1 after source drift "
                    "retry=%d/%d sleep=%.1fs",
                    window_key,
                    retry_number,
                    _WINDOW_RETRY_MAX,
                    _WINDOW_RETRY_DELAY_SECONDS,
                )
                if output_json:
                    interim = dict(report)
                    interim["status"] = "running"
                    interim["checkpoint"] = checkpoint.to_dict()
                    Path(output_json).parent.mkdir(parents=True, exist_ok=True)
                    Path(output_json).write_text(
                        json.dumps(interim, indent=2, default=str),
                        encoding="utf-8",
                    )
                time.sleep(_WINDOW_RETRY_DELAY_SECONDS)
                continue
            usable_partial = bool(window_transformed > 0 and not persist_failed)
            w_status = "completed" if fully_ok else ("partial" if usable_partial else "failed")
            if fully_ok:
                checkpoint.completed_windows.append(window_key)
                checkpoint.total_windows_completed += 1
                checkpoint.total_contracts_fetched += window_transformed
                checkpoint.current_window_start = None
                checkpoint.last_error = None
                checkpoint.meta.pop("in_progress_window", None)
                report["totals"]["windows_ok"] += 1
            else:
                checkpoint.total_windows_failed += 1
                checkpoint.last_error = "; ".join(window_errors[:3])
                if usable_partial:
                    report["totals"]["windows_partial"] += 1
                else:
                    report["totals"]["windows_failed"] += 1
                if any("source_population_drift" in err for err in window_errors):
                    failure_classifications.extend(
                        {"error": err, **classify_incident_error_text(err)}
                        for err in window_errors
                        if "source_population_drift" in err
                    )
                logger.warning(
                    "Window %s NOT marked complete (errors=%d, transformed=%d)",
                    window_key,
                    len(window_errors),
                    window_transformed,
                )
            # Keep run_id binding fresh on every save
            _apply_run_id_to_checkpoint(checkpoint, run_id)
            save_checkpoint(checkpoint)

            report["windows"].append(
                {
                    "window_key": window_key,
                    "status": w_status,
                    "pages": window_pages,
                    "transformed": window_transformed,
                    "inserted": window_inserted,
                    "skipped": window_skipped,
                    "errors": window_errors[:5],
                    "failure_classifications": failure_classifications,
                    "retry_telemetry": retry_telemetry,
                    "pages_reprocessed": min(window_pages, old_last_page),
                    "resume_policy": "replay_from_page_1_unstable_upstream_order",
                    "elapsed_seconds": elapsed,
                    "population_drift": drift_report,
                }
            )
            logger.info(
                "Window %s %s pages=%d transformed=%d ins=%d skip=%d t=%.1fs",
                window_key,
                w_status,
                window_pages,
                window_transformed,
                window_inserted,
                window_skipped,
                elapsed,
            )
            # Intermediate evidence so a kill mid-run still leaves a non-empty terminal-ish file
            if output_json:
                interim = dict(report)
                interim["status"] = "running"
                interim["checkpoint"] = checkpoint.to_dict()
                Path(output_json).parent.mkdir(parents=True, exist_ok=True)
                Path(output_json).write_text(json.dumps(interim, indent=2, default=str), encoding="utf-8")

            cur_date = window_end + timedelta(days=1)
            if is_source_outage_window(w_status, window_errors, persistence_failed=persist_failed):
                outage_streak += 1
            else:
                outage_streak = 0
            if _SOURCE_OUTAGE_WINDOWS and outage_streak >= _SOURCE_OUTAGE_WINDOWS and cur_date < today:
                deferred = remaining_window_keys(
                    cur_date,
                    today=today,
                    closed_through=closed_through,
                    window_days=window_days,
                )
                report["totals"]["windows_deferred_source_outage"] = len(deferred)
                report["source_outage"] = {
                    "tripped": True,
                    "threshold_windows": _SOURCE_OUTAGE_WINDOWS,
                    "consecutive_windows": outage_streak,
                    "last_failed_window": window_key,
                    "deferred_windows": deferred,
                    "last_error": window_errors[0][:300] if window_errors else None,
                }
                logger.warning(
                    "PNCP source outage: %d consecutive windows ended in transient upstream "
                    "failures (last=%s); deferring %d remaining windows without marking them complete",
                    outage_streak,
                    window_key,
                    len(deferred),
                )
                print(f"SOURCE_OUTAGE deferred={len(deferred)} after={window_key}", flush=True)
                break
            if cur_date < today:
                time.sleep(CONTRACTS_JANELA_DELAY)

        completed = datetime.now(UTC)
        report["completed_at"] = completed.isoformat()
        report["duration_seconds"] = round((completed - started).total_seconds(), 1)

        # DB proof metrics
        if conn is not None and not dry_run:
            cur = conn.cursor(cursor_factory=RealDictCursor)
            cur.execute(
                """
                SELECT COUNT(*) AS n,
                       MIN(data_publicacao) AS min_pub,
                       MAX(data_publicacao) AS max_pub
                FROM pncp_supplier_contracts
                """
            )
            row = cur.fetchone() or {}
            cur.execute(
                """
                SELECT date_trunc('month', data_publicacao)::date AS mes, COUNT(*) AS n
                FROM pncp_supplier_contracts
                WHERE data_publicacao >= CURRENT_DATE - INTERVAL '100 days'
                GROUP BY 1 ORDER BY 1
                """
            )
            monthly = [dict(r) for r in cur.fetchall()]
            for m in monthly:
                if m.get("mes") is not None:
                    m["mes"] = m["mes"].isoformat()
            cur.execute(
                """
                SELECT COUNT(*) AS n_sample
                FROM (
                  SELECT contrato_id, orgao_cnpj, valor_total, data_publicacao
                  FROM pncp_supplier_contracts
                  WHERE contrato_id IS NOT NULL
                    AND orgao_cnpj IS NOT NULL
                    AND data_publicacao IS NOT NULL
                  LIMIT 20
                ) s
                """
            )
            sample_ok = (cur.fetchone() or {}).get("n_sample", 0)

            # Optional semantic date columns (migration 051). Soft-fail if missing.
            min_assin = max_assin = None
            has_assinatura_col = False
            try:
                cur.execute(
                    """
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'pncp_supplier_contracts'
                      AND column_name = 'data_assinatura'
                    LIMIT 1
                    """
                )
                has_assinatura_col = cur.fetchone() is not None
                if has_assinatura_col:
                    cur.execute(
                        """
                        SELECT MIN(data_assinatura) AS min_a,
                               MAX(data_assinatura) AS max_a
                        FROM pncp_supplier_contracts
                        WHERE data_assinatura IS NOT NULL
                        """
                    )
                    arow = cur.fetchone() or {}
                    min_assin = arow.get("min_a")
                    max_assin = arow.get("max_a")
            except Exception as e:  # noqa: BLE001 — soft-fail for older DBs
                logger.warning("Could not report data_assinatura min/max: %s", e)

            cur.close()
            report["db"] = {
                "pncp_supplier_contracts_count": row.get("n"),
                "min_data_publicacao": row["min_pub"].isoformat() if row.get("min_pub") else None,
                "max_data_publicacao": row["max_pub"].isoformat() if row.get("max_pub") else None,
                # LEGACY: data_publicacao historically held dataAssinatura (mixed semantics).
                # Prefer data_assinatura / data_publicacao_fonte after migration 051.
                "data_publicacao_note": (
                    "legacy/mixed semantics — historically stored dataAssinatura; "
                    "prefer data_assinatura / data_publicacao_fonte (migration 051)"
                ),
                "min_data_assinatura": min_assin.isoformat() if min_assin else None,
                "max_data_assinatura": max_assin.isoformat() if max_assin else None,
                "has_data_assinatura_column": has_assinatura_col,
                "monthly": monthly,
                "sample_populated_n20": int(sample_ok),
            }

        # Final checkpoint snapshot
        report["checkpoint"] = checkpoint.to_dict()
        retention_events = report.get("storage_retention_events") or []
        degraded_retention = [
            event
            for event in retention_events
            if event.get("status")
            not in {
                "SATISFIED",
                "SATISFIED_REUSABLE",
                "WATERMARK_MET",
                "NO_PHYSICAL_GROWTH",
                "ALREADY_COMPLETED",
                "PLAN_SUFFICIENT",
            }
        ]
        report["storage_retention"] = {
            "status": "DEGRADED" if degraded_retention else "OK",
            "events": len(retention_events),
            "degraded_events": len(degraded_retention),
            "filesystem_freed_bytes": sum(
                int(event.get("filesystem_freed_bytes") or 0) for event in retention_events
            ),
            "relation_reusable_bytes": sum(
                int(event.get("relation_reusable_bytes") or 0) for event in retention_events
            ),
            "canonical_reusable_bytes": sum(
                int(event.get("canonical_reusable_bytes") or 0) for event in retention_events
            ),
            "deleted_canonical_rows": sum(
                int(event.get("deleted_canonical_rows") or 0) for event in retention_events
            ),
            "does_not_override_ingest_status": True,
        }

        # Full-coverage pilot status (never path-level alone)
        report["status"] = evaluate_pilot_status(
            report["totals"],
            planned_windows=planned_windows,
            require_full_coverage=True,
        )

        # Optional path_proof (does NOT override pilot status)
        path_proof = _build_path_proof(
            days=days,
            planned_windows=planned_windows,
            status=report["status"],
            totals=report["totals"],
            windows=report["windows"],
        )
        if path_proof is not None:
            path_proof = dict(path_proof)
            path_proof["run_id"] = run_id
            report["path_proof"] = path_proof

        # Go/no-go heuristics (P1-P5, P7 simplified)
        p = report["totals"]
        db = report.get("db") or {}
        criteria = {
            "P1_run_status": report["status"] == "success",
            "P2_date_span": bool(db.get("min_data_publicacao") and db.get("max_data_publicacao")),
            "P3_monthly": bool(db.get("monthly")),
            "P5_no_residual_page_errors": (
                p["page_errors"] == 0
                and p["windows_failed"] == 0
                and p["windows_partial"] == 0
            ),
            "P6_checkpoint_coherent": len(checkpoint.completed_windows)
            >= (p["windows_ok"] + p["windows_skipped_resume"])
            or len(checkpoint.completed_windows) >= p["windows_ok"],
            "P7_sample_fields": int(db.get("sample_populated_n20") or 0) >= 20
            or int(db.get("pncp_supplier_contracts_count") or 0) >= 20,
            "P8_full_window_coverage": (
                planned_windows > 0
                and (p["windows_ok"] + p["windows_skipped_resume"]) >= planned_windows
                and p["windows_failed"] == 0
                and p["windows_partial"] == 0
            ),
        }
        report["criteria"] = criteria
        go_label, go_reason = evaluate_go_no_go(
            report["status"],
            criteria,
            days=days,
            min_days_for_3y=CONTRACTS_FULL_DAYS,
        )
        report["go_no_go_3y"] = go_label
        report["go_no_go_reason"] = go_reason

        # Claims discipline
        report["claims_allowed"] = [
            "Resumable pilot runner exists; partial windows are not marked complete on page errors",
        ]
        if int(p.get("windows_ok") or 0) >= 1 or (path_proof and path_proof.get("status") == "success"):
            report["claims_allowed"].append("At least one full day/window completed with 0 page errors (path_proof)")
        if int((db or {}).get("pncp_supplier_contracts_count") or 0) >= 1000:
            report["claims_allowed"].append("Contracts persisted in pncp_supplier_contracts (see db counts)")
        report["claims_forbidden"] = [
            "Full 90-day national pilot completed"
            if report["status"] != "success"
            else "Unsupervised 3y without re-validation",
            "GO for unsupervised 3-year backfill" if go_label != "GO" else "Skip re-check after schema changes",
            "CONTRATOS_95",
        ]

    finally:
        if conn is not None:
            conn.close()

    # Attach evidence block, write final JSON once, then stamp output_hash of that write.
    evidence = build_run_evidence(
        run_id=run_id,
        started_at=report.get("started_at"),
        completed_at=report.get("completed_at"),
        command="scripts/crawl/run_contracts_90d_pilot.py",
        args={
            "days": days,
            "window_days": window_days,
            "mode": mode,
            "dry_run": dry_run,
            "planned_windows": planned_windows,
            "checkpoint_dir": ckpt_dir,
            "query_kind": query_kind,
            "range_end": closed_through.isoformat(),
        },
        checkpoint_path=checkpoint_path,
        checkpoint_hash=sha256_file(checkpoint_path),
        output_path=str(output_json) if output_json else None,
        output_hash=None,
        status=report.get("status"),
        errors=report.get("errors") or [],
        criteria=report.get("criteria") or {},
        claims_allowed=report.get("claims_allowed") or [],
        claims_forbidden=report.get("claims_forbidden") or [],
        counts_after={
            "inserted": report["totals"].get("inserted"),
            "transformed": report["totals"].get("transformed"),
            "windows_ok": report["totals"].get("windows_ok"),
            "windows_failed": report["totals"].get("windows_failed"),
            "windows_skipped_resume": report["totals"].get("windows_skipped_resume"),
            "planned_windows": planned_windows,
        },
        previous_run_ids=previous_run_ids,
    )
    report["evidence"] = evidence
    report["git_sha"] = evidence.get("git_sha")
    report["git_branch"] = evidence.get("git_branch")

    if output_json:
        out = Path(output_json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        # Hash of the written artifact (pre self-hash); re-write once with hash set.
        report["evidence"]["output_hash"] = sha256_file(out)
        out.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        logger.info("Wrote evidence %s run_id=%s", out, run_id)

    # Fail-closed proof coherence for terminal non-failed reports with path_proof
    if report.get("status") != "running" and report.get("path_proof"):
        try:
            assert_proof_run_coherence(report)
        except ValueError as e:
            logger.error("Proof coherence failed: %s", e)
            report.setdefault("errors", []).append(f"proof_coherence: {e}")
            if report.get("status") == "success":
                report["status"] = "partial"
                report["go_no_go_3y"] = "NO-GO"
                report["go_no_go_reason"] = str(e)
                if output_json:
                    Path(output_json).write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")

    return report


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    ap = argparse.ArgumentParser(description="PNCP contracts 90d resumable pilot")
    ap.add_argument(
        "--dsn",
        default=os.getenv("DATABASE_URL") or os.getenv("LOCAL_DATALAKE_DSN"),
        help="PostgreSQL DSN",
    )
    ap.add_argument(
        "--output-json",
        default="output/contracts/pilot-90d-next30d.json",
    )
    ap.add_argument("--days", type=int, default=CONTRACTS_FULL_DAYS)
    ap.add_argument(
        "--reset-checkpoint",
        action="store_true",
        help="Clear completed_windows for a fresh pilot range (keeps file path)",
    )
    ap.add_argument(
        "--checkpoint-dir",
        default=None,
        help="Isolated checkpoint dir (default: data/contracts_checkpoints/a5_next30d)",
    )
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--seal",
        action="store_true",
        help="Machine-seal terminal artifact from checkpoint (no network/DB)",
    )
    ap.add_argument(
        "--seal-windows-json",
        default=None,
        help="Optional JSON file with windows[] + totals + path_proof + db for seal",
    )
    ap.add_argument(
        "--allow-cross-run-resume",
        action="store_true",
        help="Allow rebinding checkpoint from another run_id (operational resume)",
    )
    args = ap.parse_args()
    if not args.dsn and not args.dry_run and not args.seal:
        print("ERROR: --dsn or DATABASE_URL required (or --seal / --dry-run)", file=sys.stderr)
        return 2

    if args.allow_cross_run_resume:
        os.environ["CONTRACTS_ALLOW_CROSS_RUN_RESUME"] = "1"

    _configure_checkpoint_dir(args.checkpoint_dir)

    if args.reset_checkpoint:
        cp = load_checkpoint("full")
        cp.completed_windows = []
        cp.current_window_start = None
        cp.total_windows_completed = 0
        cp.total_windows_failed = 0
        cp.total_contracts_fetched = 0
        cp.last_error = None
        # Preserve meta.run_ids history when resetting windows
        save_checkpoint(cp)
        logging.getLogger("contracts_90d_pilot").info("Checkpoint reset for mode=full")

    if args.seal:
        windows_detail = None
        totals_override = None
        path_proof_override = None
        db_snapshot = None
        if args.seal_windows_json:
            payload = json.loads(Path(args.seal_windows_json).read_text(encoding="utf-8"))
            windows_detail = payload.get("windows")
            totals_override = payload.get("totals")
            path_proof_override = payload.get("path_proof")
            db_snapshot = payload.get("db")
        try:
            report = seal_pilot_artifact(
                days=args.days,
                checkpoint_dir=args.checkpoint_dir,
                output_json=args.output_json,
                windows_detail=windows_detail,
                totals_override=totals_override,
                path_proof_override=path_proof_override,
                db_snapshot=db_snapshot,
                allow_cross_run_resume=True,
            )
        except ValueError as e:
            print(f"ERROR: seal failed: {e}", file=sys.stderr)
            return 2
    else:
        report = run_pilot(
            args.dsn or "",
            days=args.days,
            output_json=args.output_json,
            dry_run=args.dry_run,
            checkpoint_dir=args.checkpoint_dir,
        )
    summary_keys = (
        "run_id",
        "status",
        "totals",
        "planned_windows",
        "go_no_go_3y",
        "duration_seconds",
        "db",
        "path_proof",
        "storage_retention",
    )
    print(
        json.dumps(
            {k: report[k] for k in summary_keys if k in report},
            indent=2,
            default=str,
        )
    )
    # Record successful pilot in ingestion_runs so freshness_gate can see contracts.
    if report.get("status") in {"success", "partial"} and args.dsn and not args.dry_run and not args.seal:
        try:
            _record_contracts_ingestion_run(args.dsn, report)
        except Exception as exc:  # noqa: BLE001 — never mask pilot result
            print(f"WARN: failed to write ingestion_runs for contracts: {exc}", file=sys.stderr)
    if (report.get("storage_retention") or {}).get("status") == "DEGRADED":
        print(
            "ERROR: storage retention degraded after durable ingest; "
            f"exit={EXIT_RETENTION_DEGRADED}",
            file=sys.stderr,
        )
        return EXIT_RETENTION_DEGRADED
    if report["status"] == "success":
        return 0
    if report["status"] == "partial":
        return 3
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

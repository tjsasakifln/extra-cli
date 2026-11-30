"""PNCP nightly outage breaker, bounded replays and typed storage refusal.

Evidence (ec-prod, 2026-11-20..30): every night ~04:00-04:35 BRT PNCP answered
HTTP 503 for all seven incremental windows in both attempts (98 failed requests
per night) and the window only recovered at the 08:00 slot.  Between 23 and
25/11 the storage guard refused every batch and the only trace was a generic
``service_failed`` line in the OnFailure ledger.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.crawl.contracts_crawler import FetchResult, FetchStatus
from scripts.crawl.run_contracts_90d_pilot import (
    StorageHeadroomRefusedError,
    _note_storage_refusal,
    _storage_preflight,
    is_source_outage_window,
)
from scripts.crawl.run_contracts_incremental import (
    EXIT_RETRYABLE_SOURCE,
    EXIT_SOURCE_OUTAGE,
    EXIT_STORAGE_REFUSED,
    failure_exit_for_report,
    outage_retry_delays,
    retry_exit_for_report,
    run_with_bounded_retries,
)

PNCP_503 = "HTTP 503: <html><body><h1>503 Service Unavailable</h1>"


def _pilot(monkeypatch: pytest.MonkeyPatch):
    from scripts.crawl import run_contracts_90d_pilot as pilot

    monkeypatch.setattr(pilot, "CONTRACTS_REQUEST_DELAY", 0)
    monkeypatch.setattr(pilot, "CONTRACTS_JANELA_DELAY", 0)
    monkeypatch.setattr(pilot, "UPSERT_BATCH", 1)
    monkeypatch.setattr(pilot, "transform", lambda rows: rows)
    monkeypatch.setattr(pilot, "_SOURCE_OUTAGE_WINDOWS", 2)
    return pilot


def _unavailable(*_args, **_kwargs) -> FetchResult:
    return FetchResult(status=FetchStatus.HTTP_SERVER_ERROR, error_message=PNCP_503)


def _data(page: int, key: str) -> FetchResult:
    return FetchResult(
        status=FetchStatus.SUCCESS_DATA,
        items=[{"numeroControlePNCP": f"{key}-{page}"}],
        total_records=1,
        total_pages=1,
        current_page=page,
    )


def test_outage_breaker_defers_remaining_windows_after_two_failed_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pilot = _pilot(monkeypatch)
    windows_requested: list[str] = []

    def fetch(start, _end, page, **_kwargs):
        windows_requested.append(start)
        return _unavailable()

    monkeypatch.setattr(pilot, "_fetch_page_with_retry", fetch)
    report = pilot.run_pilot(
        "", days=7, window_days=1, dry_run=True, checkpoint_dir=str(tmp_path), run_id="outage-breaker"
    )

    assert len(windows_requested) == 2, "only two windows may be spent on a down source"
    outage = report["source_outage"]
    assert outage["tripped"] is True
    assert outage["consecutive_windows"] == 2
    assert len(outage["deferred_windows"]) == 5
    assert report["totals"]["windows_deferred_source_outage"] == 5
    assert report["status"] == "failed"
    assert report["checkpoint"]["completed_windows"] == []
    assert retry_exit_for_report(report) == EXIT_SOURCE_OUTAGE


def test_breaker_needs_consecutive_outage_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pilot = _pilot(monkeypatch)
    window_order: list[str] = []

    def fetch(start, _end, page, **_kwargs):
        if start not in window_order:
            window_order.append(start)
        # Alternate: odd windows fail upstream, even windows succeed.
        if len(window_order) % 2:
            return _unavailable()
        return _data(page, start)

    monkeypatch.setattr(pilot, "_fetch_page_with_retry", fetch)
    report = pilot.run_pilot(
        "", days=5, window_days=1, dry_run=True, checkpoint_dir=str(tmp_path), run_id="outage-alternating"
    )

    assert len(window_order) == 5, "an isolated failure must not abort healthy windows"
    assert report["source_outage"]["tripped"] is False
    assert report["totals"]["windows_deferred_source_outage"] == 0
    assert retry_exit_for_report(report) == EXIT_RETRYABLE_SOURCE


def test_breaker_disabled_with_zero(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pilot = _pilot(monkeypatch)
    monkeypatch.setattr(pilot, "_SOURCE_OUTAGE_WINDOWS", 0)
    windows: set[str] = set()

    def fetch(start, _end, page, **_kwargs):
        windows.add(start)
        return _unavailable()

    monkeypatch.setattr(pilot, "_fetch_page_with_retry", fetch)
    report = pilot.run_pilot(
        "", days=3, window_days=1, dry_run=True, checkpoint_dir=str(tmp_path), run_id="outage-disabled"
    )
    assert len(windows) == 3
    assert report["source_outage"]["tripped"] is False


def test_only_transient_upstream_page_failures_count_as_outage() -> None:
    page_503 = f"Page 1: [http_server_error] {PNCP_503}"
    assert is_source_outage_window("failed", [page_503], persistence_failed=False)
    assert is_source_outage_window(
        "partial", ["Page 2: [connection_failed] timed out"], persistence_failed=False
    )
    assert not is_source_outage_window("completed", [], persistence_failed=False)
    assert not is_source_outage_window("failed", [], persistence_failed=False)
    assert not is_source_outage_window(
        "failed", ["source_population_drift:totalRegistros 8 -> 9"], persistence_failed=False
    )
    assert not is_source_outage_window(
        "failed", ["Page 1: [http_client_error] 400"], persistence_failed=False
    )
    assert not is_source_outage_window("failed", [page_503], persistence_failed=True)
    assert not is_source_outage_window(
        "failed", [page_503, "upsert failed window=x page~1: boom"], persistence_failed=False
    )


def _sequence(*results: int):
    values = iter(results)
    calls: list[int] = []

    def run() -> int:
        calls.append(1)
        return next(values)

    return run, calls


def test_outage_replays_follow_progressive_schedule_until_source_returns() -> None:
    run, calls = _sequence(EXIT_SOURCE_OUTAGE, EXIT_SOURCE_OUTAGE, 0)
    sleeps: list[float] = []
    result = run_with_bounded_retries(
        run, sleep=sleeps.append, clock=lambda: 0.0, outage_delays=(300, 900, 1800, 1800)
    )
    assert result == 0
    assert len(calls) == 3
    assert sleeps == [300, 900]


def test_outage_replays_are_bounded_and_end_as_retryable_77() -> None:
    run, calls = _sequence(*([EXIT_SOURCE_OUTAGE] * 5))
    sleeps: list[float] = []
    result = run_with_bounded_retries(
        run, sleep=sleeps.append, clock=lambda: 0.0, outage_delays=(300, 900, 1800, 1800)
    )
    assert result == EXIT_RETRYABLE_SOURCE, "internal 69 never reaches systemd"
    assert len(calls) == 5
    assert sleeps == [300, 900, 1800, 1800]


def test_outage_replays_respect_wall_clock_budget() -> None:
    now = {"t": 0.0}
    run, calls = _sequence(*([EXIT_SOURCE_OUTAGE] * 5))

    def sleep(seconds: float) -> None:
        now["t"] += seconds

    result = run_with_bounded_retries(
        run,
        sleep=sleep,
        clock=lambda: now["t"],
        outage_delays=(300, 900, 1800, 1800),
        budget_seconds=1500,
    )
    assert result == EXIT_RETRYABLE_SOURCE
    assert len(calls) == 3
    assert now["t"] == 1200


def test_structural_and_storage_failures_are_never_replayed() -> None:
    for code in (1, EXIT_STORAGE_REFUSED):
        run, calls = _sequence(code)
        sleeps: list[float] = []
        assert run_with_bounded_retries(run, sleep=sleeps.append, clock=lambda: 0.0) == code
        assert len(calls) == 1 and sleeps == []


def test_generic_transient_failure_keeps_single_replay_then_may_enter_outage() -> None:
    run, calls = _sequence(EXIT_RETRYABLE_SOURCE, EXIT_SOURCE_OUTAGE, 0)
    sleeps: list[float] = []
    assert (
        run_with_bounded_retries(
            run, sleep=sleeps.append, clock=lambda: 0.0, outage_delays=(900,)
        )
        == 0
    )
    assert sleeps == [300, 900]


def test_outage_delay_env_parsing() -> None:
    assert outage_retry_delays({}) == (300, 900, 1800, 1800)
    assert outage_retry_delays({"CONTRACTS_OUTAGE_RETRY_DELAYS_SECONDS": "60, 120"}) == (60.0, 120.0)
    assert outage_retry_delays({"CONTRACTS_OUTAGE_RETRY_DELAYS_SECONDS": " "}) == (300, 900, 1800, 1800)
    with pytest.raises(ValueError):
        outage_retry_delays({"CONTRACTS_OUTAGE_RETRY_DELAYS_SECONDS": "-1"})


def test_storage_refusal_is_typed_with_bytes_and_action(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class FakeReport:
        status = "SHORTFALL"

    monkeypatch.setenv("STORAGE_RETENTION_APPLY", "1")
    monkeypatch.setenv("STORAGE_RETENTION_LOW_FREE_BYTES", "53687091200")
    monkeypatch.setenv("STORAGE_RETENTION_SPACE_PATH", str(tmp_path))
    monkeypatch.setattr(
        "scripts.ops.storage_retention.filesystem_free_bytes", lambda _path: 51627741184
    )
    monkeypatch.setattr(
        "scripts.ops.storage_retention.run_retention", lambda **_kwargs: FakeReport()
    )

    with pytest.raises(StorageHeadroomRefusedError) as excinfo:
        _storage_preflight(object(), [{"contrato_id": "abc"}], writer_fence_already_held=True)

    exc = excinfo.value
    assert isinstance(exc, RuntimeError), "callers catching RuntimeError keep working"
    assert str(exc).startswith("storage_low_free: storage retention preflight refused batch")
    evidence = exc.as_evidence()
    assert evidence["reason_code"] == "storage_low_free"
    assert evidence["available_bytes"] == 51627741184
    assert evidence["shortfall_bytes"] == evidence["required_bytes"] - 51627741184
    assert str(tmp_path) in evidence["action"]

    report: dict = {}
    _note_storage_refusal(report, RuntimeError("unrelated"))
    assert "storage_refusal" not in report
    _note_storage_refusal(report, exc)
    assert report["storage_refusal"]["reason_code"] == "storage_low_free"


def test_storage_refusal_gets_its_own_exit_instead_of_generic_failure() -> None:
    error = (
        "upsert failed window=20261116_20261116 page~1: storage_low_free: storage retention "
        "preflight refused batch before mutation after cleanup: available=1 required=2 low_free=2"
    )
    report = {
        "windows": [{"errors": [error]}],
        "storage_refusal": {
            "reason_code": "storage_low_free",
            "available_bytes": 1,
            "required_bytes": 2,
            "action": "free disk",
        },
    }
    assert failure_exit_for_report(report) == EXIT_STORAGE_REFUSED
    report.pop("storage_refusal")
    assert failure_exit_for_report(report) == 1
    assert failure_exit_for_report(
        {"windows": [{"errors": [f"Page 1: [http_server_error] {PNCP_503}"]}]}
    ) == EXIT_RETRYABLE_SOURCE

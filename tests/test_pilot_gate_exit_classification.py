"""A missing human pilot approval is a governance hold, not a technical crash.

Evidence (ec-prod, 2026-11-30): ``extra-weekly`` exited 1 (EXIT_TECH) with
``pdf_status=FAILED:PILOT_APPROVAL_MISSING: universe_entities=1093 > 30`` and
``extra-process-documents-incremental`` exited 1 with ``terminal_state=BLOCKED``.
Both kept the units failed with an exit that pointed operators at code instead
of at the approval owner.
"""

from __future__ import annotations

import json

from scripts.ops.multi_source_open_pack.pilot_gate import PilotGateDecision, PilotScaleBlockedError
from scripts.ops.weekly_cycle import (
    EXIT_BLOCKED,
    EXIT_TECH,
    CollectionRun,
    StageResult,
    compute_exit_code,
    pilot_gate_blocker,
)

JOURNAL_PDF_STATUS = "FAILED:PILOT_APPROVAL_MISSING: universe_entities=1093 > 30"


def _successful_opportunities() -> CollectionRun:
    run = CollectionRun.start(source="pncp_opportunities", collection_id="c", collector_version="t")
    run.finish(
        records_obtained=10,
        records_persisted=10,
        request_completed=True,
        scope_complete=True,
    )
    return run


def _stages(delivery_status: str) -> list[StageResult]:
    return [
        StageResult(name="validate_db", status="ok"),
        StageResult(name="collect", status="ok"),
        StageResult(name="quality", status="ok"),
        StageResult(name="intelligence", status="ok", detail={"counts": {"opportunities": 50}}),
        StageResult(name="delivery", status=delivery_status, detail={"pdf_ok": False}),
    ]


def test_pilot_gate_codes_are_recognised_from_pdf_status() -> None:
    assert pilot_gate_blocker(JOURNAL_PDF_STATUS) == "PILOT_APPROVAL_MISSING"
    assert pilot_gate_blocker("FAILED:PILOT_APPROVAL_INVALID: sha mismatch") == "PILOT_APPROVAL_INVALID"
    assert pilot_gate_blocker("FAILED:reportlab crashed") is None
    assert pilot_gate_blocker("GENERATED") is None
    assert pilot_gate_blocker(None) is None


def test_pilot_hold_exits_blocked_while_real_delivery_failure_stays_technical() -> None:
    run = _successful_opportunities()
    assert compute_exit_code(_stages("blocked"), [run], strict=True) == EXIT_BLOCKED
    assert compute_exit_code(_stages("fail"), [run], strict=True) == EXIT_TECH


def test_process_documents_pilot_hold_exits_blocked_with_next_action(monkeypatch, capsys) -> None:
    from scripts.process_documents import cli

    decision = PilotGateDecision(
        required=True,
        approved=False,
        code="PILOT_APPROVAL_MISSING",
        evidence="universe_entities=407 > 30",
    )

    def blocked(_args) -> int:
        raise PilotScaleBlockedError(decision)

    parser = cli.build_parser()
    original_parse = parser.parse_args

    def parse(argv=None):
        args = original_parse(argv)
        args.func = blocked
        return args

    parser.parse_args = parse  # type: ignore[method-assign]
    monkeypatch.setattr(cli, "build_parser", lambda: parser)

    assert cli.main(["incremental", "--limit", "1"]) == cli.EXIT_PILOT_BLOCKED == EXIT_BLOCKED
    payload = json.loads(capsys.readouterr().out)
    assert payload["terminal_state"] == "BLOCKED"
    assert payload["queue_mutated"] is False
    assert payload["pilot_gate"]["code"] == "PILOT_APPROVAL_MISSING"
    assert "EXTRA_PILOT_APPROVAL" in payload["next_action"]

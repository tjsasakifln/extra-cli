"""Versioned units must call CLIs that accept their arguments.

Evidence (ec-prod, 2026-11-30): ``extra-public-read-refresh.service`` ran
``python -m scripts.public_read refresh`` every day and failed with
``invalid choice: 'refresh'``. The unit was hand-installed and never versioned,
so nothing compared it with the CLI. These tests keep every versioned unit in
step with its module parser and record the retirement of the orphan.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import re
import shlex
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UNIT_DIR = ROOT / "deploy" / "systemd"
RETIRED = UNIT_DIR / "retired-units.json"
_PLACEHOLDER = re.compile(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|%[a-zA-Z]")


def _module_invocations() -> list[tuple[str, str, list[str]]]:
    found: list[tuple[str, str, list[str]]] = []
    for unit in sorted(UNIT_DIR.glob("*.service")):
        text = unit.read_text(encoding="utf-8").replace("\\\n", " ")
        for line in text.splitlines():
            if not line.startswith("ExecStart=") or line.strip() == "ExecStart=":
                continue
            tokens = shlex.split(line[len("ExecStart=") :])
            if "-m" not in tokens:
                continue
            index = tokens.index("-m")
            found.append((unit.name, tokens[index + 1], tokens[index + 2 :]))
    return found


def _parser_for(module: str) -> argparse.ArgumentParser | None:
    for candidate in (f"{module}.cli", module):
        try:
            loaded = importlib.import_module(candidate)
        except ModuleNotFoundError as exc:
            if exc.name and candidate.startswith(exc.name):
                continue
            raise
        build = getattr(loaded, "build_parser", None)
        if callable(build):
            return build()
    return None


def _subcommands(parser: argparse.ArgumentParser) -> set[str]:
    for action in parser._actions:  # noqa: SLF001 - argparse exposes no public accessor
        if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
            return set(action.choices)
    return set()


INVOCATIONS = _module_invocations()
# Modules that build their parser inline cannot be introspected here; they are
# covered by their own tests. Only modules exposing ``build_parser`` are checked.
CHECKED = [item for item in INVOCATIONS if _parser_for(item[1]) is not None]


def test_unit_scan_finds_module_invocations() -> None:
    assert len(INVOCATIONS) >= 20
    assert len(CHECKED) >= 8


@pytest.mark.parametrize(
    ("unit", "module", "argv"),
    CHECKED,
    ids=[f"{unit}:{module}" for unit, module, _ in CHECKED],
)
def test_versioned_unit_argv_is_accepted_by_module_cli(unit: str, module: str, argv: list[str]) -> None:
    parser = _parser_for(module)
    assert parser is not None
    if any(_PLACEHOLDER.search(token) for token in argv):
        # systemd expands ${VAR}/%i at runtime; the subcommand itself is literal.
        commands = _subcommands(parser)
        if commands:
            assert argv and argv[0] in commands, f"{unit}: {argv[:1]} not in {sorted(commands)}"
        return
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stderr(stderr):
            parser.parse_args(argv)
    except SystemExit as exc:  # argparse reports usage errors through SystemExit
        pytest.fail(f"{unit}: python -m {module} {' '.join(argv)} -> {stderr.getvalue().strip()}")
        raise AssertionError from exc


def test_retired_units_are_recorded_and_absent_from_deploy() -> None:
    manifest = json.loads(RETIRED.read_text(encoding="utf-8"))
    assert manifest["schema"] == "extra-cli/retired-systemd-units/1.0.0"
    names = {entry["unit"] for entry in manifest["units"]}
    assert "extra-public-read-refresh.service" in names
    for entry in manifest["units"]:
        assert entry["decision"] == "RETIRE"
        assert entry["reason"] and entry["evidence"] and entry["host_actions"]
        for name in [entry["unit"], *entry.get("companions", [])]:
            assert not (UNIT_DIR / name).exists(), f"{name} is retired but still versioned"
        assert any("reset-failed" in action for action in entry["host_actions"])


def test_public_read_cli_still_rejects_the_retired_refresh_invocation() -> None:
    """If a refresh subcommand is ever added, re-evaluate the retirement record."""
    parser = _parser_for("scripts.public_read")
    assert parser is not None
    assert "refresh" not in _subcommands(parser)

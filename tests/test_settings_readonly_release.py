"""config.settings must import from a read-only immutable release tree.

Evidence (ec-prod, 2026-11-30): pinning extra-health-check / extra-check-alerts
to /opt/extra-consultoria-releases/<sha> failed at import with
``PermissionError: ... /data/intel`` because settings created output
directories inside the release.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest


def test_settings_import_survives_read_only_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    import config.settings as settings

    def refuse(self: Path, *args, **kwargs) -> None:
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "mkdir", refuse)
    reloaded = importlib.reload(settings)
    assert reloaded.INTEL_DIR.name == "intel"
    monkeypatch.undo()
    importlib.reload(settings)

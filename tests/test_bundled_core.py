"""Guard the bundled core copies in both skills against drift."""

from __future__ import annotations

from pathlib import Path

import pytest

SKILLS = Path(__file__).parents[1] / "skills"
SHARED = [
    "scripts/workspace.py",
    "scripts/monitor.py",
    "references/workspace-api.md",
    "examples/targets.csv",
    "requirements.txt",
]


@pytest.mark.parametrize("relative", SHARED)
def test_gws_bundles_identical_core(relative: str) -> None:
    local = (SKILLS / "web-update-report" / relative).read_bytes()
    gws = (SKILLS / "web-update-report-gws" / relative).read_bytes()
    assert local == gws

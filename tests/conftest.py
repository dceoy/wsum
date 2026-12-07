"""Test path configuration."""

from __future__ import annotations

import os
import sys
from pathlib import Path

SCRIPTS = Path(__file__).parents[1] / "skills" / "web-update-report" / "scripts"
GWS_SCRIPTS = Path(__file__).parents[1] / "skills/web-update-report-gws/scripts"
sys.path.insert(0, str(GWS_SCRIPTS))
# Core path goes first so `import workspace` resolves to it (gws copy is identical).
sys.path.insert(0, str(SCRIPTS))

# The fetcher switches to proxy mode when the standard proxy environment is set.
# Keep the suite in direct mode unless a test configures a proxy itself.
for _name in [name for name in os.environ if name.lower().endswith("_proxy")]:
    del os.environ[_name]

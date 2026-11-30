"""The progress script keeps the keyboard's place while it replaces a page's live parts."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


def test_a_refresh_keeps_focus_on_buttons_links_and_summaries() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed for the browser controller check.")
    root = Path(__file__).parents[2]
    done = subprocess.run(
        [
            node,
            str(Path(__file__).with_name("fixtures") / "dashboard_progress_browser.cjs"),
            str(root / "src/shijhon/dashboard/static"),
        ],
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr

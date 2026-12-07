"""The confirmations the Albums with a joined artist name page shows: those under way are
never dropped; finished ones, the latest few for an hour."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

from shijhon.artist_lists.repair import Confirmed
from shijhon.dashboard.joined_artists import KEPT, KEPT_SECONDS, Job, Pages


def test_confirmations_under_way_stay_and_finished_ones_are_capped() -> None:
    pages = Pages(SimpleNamespace())  # type: ignore[arg-type]
    now = time.time()
    done = Confirmed("written", names=("Ash", "Bell"))
    jobs: dict[str, Any] = {}
    jobs["old-running"] = Job("old-running", "", "A & B", ("A", "B"), now - 10 * KEPT_SECONDS)
    for n in range(KEPT + 5):
        jobs[f"done-{n}"] = Job(f"done-{n}", "", "A & B", ("A", "B"), now - 100 + n, done)
    jobs["stale"] = Job("stale", "", "A & B", ("A", "B"), now - 2 * KEPT_SECONDS, done)
    jobs["running"] = Job("running", "", "A & B", ("A", "B"), now)
    pages.jobs = jobs
    shown = {job.album_id for job in pages._recent()}
    assert {"old-running", "running"} <= shown
    assert "stale" not in shown
    finished = {key for key in shown if key.startswith("done-")}
    assert finished == {f"done-{n}" for n in range(5, KEPT + 5)}  # (the latest ones)

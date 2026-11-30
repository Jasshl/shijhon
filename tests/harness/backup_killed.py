"""The backup job in a process of its own, killed with SIGKILL at one of its steps (suite
R): no handler and no ``finally`` runs, as with a power loss or a kill. Shijhon is stopped
(the job holds its writer lock for the moment).

Run as ``python -m tests.harness.backup_killed '<spec as JSON>' <step>``: the spec names
Shijhon's database, Navidrome's database, the library and the backups folder. Exits with 3
when the step was never reached.
"""

from __future__ import annotations

import json
import os
import signal
import sys
from pathlib import Path

from shijhon.backups import capture, job, sets
from shijhon.config import load_settings
from tests.harness.engine import PLACEHOLDER_FOLDER

NOT_REACHED = 3


def main(spec: dict[str, str], kill_at: str) -> None:
    def step(name: str) -> None:
        if name == kill_at:
            os.kill(os.getpid(), signal.SIGKILL)

    database = Path(spec["database"])
    settings = load_settings(None, state_dir=database.parent)
    plan = capture.Plan(
        database,
        Path(spec["navidrome_db"]),
        Path(spec["music"]),
        PLACEHOLDER_FOLDER,
        Path(spec["folder"]),
        job._locked(settings),
        state=sets.STOPPED,
        step=step,
    )
    capture.make(plan)
    sys.exit(NOT_REACHED)


if __name__ == "__main__":
    main(json.loads(sys.argv[1]), sys.argv[2])

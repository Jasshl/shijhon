"""Runs a command for as long as the process that started this one lives: the practice
restore's throwaway Navidrome ends with the practice, also when the practice is killed
outright.

The starter holds the write end of this process's standard input and never writes to it;
its end - the kernel closes the starter's files however it ends - means the starter is
gone: the command then gets SIGTERM and, after a grace period, SIGKILL. A SIGTERM to this
process reaches the command too.

    python -m shijhon.backups.tether <command> [args...]
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading

GRACE_SECONDS = 10.0


def main(argv: list[str]) -> int:
    stopping: list[int] = []
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda signum, frame: stopping.append(signum))
    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL)

    def stop() -> None:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                child.kill()

    def watch() -> None:
        while True:
            try:
                if not os.read(0, 4096):
                    break
            except InterruptedError:
                continue
            except OSError:
                break
        stop()

    threading.Thread(target=watch, daemon=True).start()
    while child.poll() is None:
        if stopping:
            stop()
            break
        try:
            child.wait(0.2)
        except subprocess.TimeoutExpired:
            continue
    status = child.wait()
    return status if status >= 0 else 128 - status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

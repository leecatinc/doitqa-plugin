"""Refresh the installed DoItQA Claude Code plugin, independently of MCP authentication."""

import os
from datetime import date
from pathlib import Path
import subprocess
import sys
import time


def lock(state, manual):
    """Serialize updates across sessions. Closing the file releases the OS lock, even on a crash."""
    deadline = time.monotonic() + 100
    while True:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(state.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(state, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except (BlockingIOError, PermissionError):
            if not manual:
                return False
            if time.monotonic() >= deadline:
                raise TimeoutError("Another DoItQA update is still running")
            time.sleep(0.2)


def day_file():
    profile = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return profile / "plugins/doitqa-update-day"


def today():
    return date.today().isoformat().encode("ascii")


def update(manual):
    if not manual and os.environ.get("DOITQA_AUTO_UPDATE") == "0":
        return
    path = day_file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a+b") as state:
        state.seek(0)
        if not lock(state, manual):
            return
        day = today()
        if not manual and state.read() == day:
            return
        # Charge an attempt before networking, including timeouts and failed checks.
        state.seek(0)
        state.truncate()
        state.write(day)
        state.flush()
        # Updating a plugin alone can use a stale marketplace checkout.
        for args in (["marketplace", "update", "doitqa"], ["update", "doitqa@doitqa"]):
            subprocess.run(["claude", "plugin", *args], check=True, timeout=45,
                           stdin=subprocess.DEVNULL, stdout=None if manual else subprocess.DEVNULL,
                           stderr=None if manual else subprocess.DEVNULL)


def launch():
    # Claude may stop its async hooks as soon as a short CLI session ends.
    # Give the bounded updater its own session and no inherited hook streams.
    if os.environ.get("DOITQA_AUTO_UPDATE") == "0":
        return
    try:
        if day_file().read_bytes() == today():
            return
    except OSError:
        pass
    try:
        subprocess.Popen([sys.executable, "-I", str(Path(__file__).resolve()), "--daily"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError:
        pass


def main(argv):
    if argv == ["--background"]:
        launch()
        return 0
    if argv not in (["--daily"], ["--now"]):
        return 64
    manual = argv == ["--now"]
    try:
        update(manual)
    except (OSError, subprocess.SubprocessError) as exc:
        if manual:
            print(f"DoItQA update failed: {exc}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

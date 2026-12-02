"""The "closed on purpose" flag (Jarvis #1107).

Two jobs keep VoiceClip alive: launchd's KeepAlive and the watchdog. Neither can
tell a crash from a deliberate quit, so a Quit from the menu came back within
minutes. One flag file, ~/.voice-clip/closed, now means "Riaan closed it on
purpose". VoiceClip itself refuses to run while the flag is there, so whatever
starts it (launchd, the watchdog, a kickstart, the Mac guard) gets the same
answer: exit 0, which the launcher mirrors, so launchd leaves it down.

The flag does not survive a restart of the Mac. A flag older than the last boot
is removed at start-up, and VoiceClip runs.

This module is imported by main.py BEFORE the heavy imports (rumps, AppKit, the
speech model), so it must stay stdlib-only. utils is stdlib-only too.
"""

import os
import re
import subprocess
import time

from utils import STATE_DIR, _log

FLAG_PATH = os.path.join(STATE_DIR, "closed")

_SEC_RE = re.compile(r"sec = (\d+)")


def boot_time():
    """The last boot as a Unix timestamp, from `sysctl kern.boottime`.

    Returns None if it cannot be read. The caller then treats the flag as valid:
    staying closed is the safer answer, and the menu-bar item can still open it."""
    try:
        out = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.boottime"],
            capture_output=True, text=True, timeout=2,
        ).stdout
    except Exception:
        return None
    m = _SEC_RE.search(out or "")
    return int(m.group(1)) if m else None


def flag_predates_boot(path=FLAG_PATH, boot=None):
    """True if the flag exists but was written before the last boot."""
    try:
        mtime = os.stat(path).st_mtime
    except FileNotFoundError:
        return False
    if boot is None:
        boot = boot_time()
    return boot is not None and mtime < boot


def is_closed(path=FLAG_PATH, boot=None):
    """True if the flag is there and was written since the last boot."""
    return os.path.exists(path) and not flag_predates_boot(path, boot)


def write_flag(reason, path=FLAG_PATH):
    """Write the flag atomically. The text is for a human reading the folder."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} closed on purpose: {reason}\n")
    os.replace(tmp, path)


def startup_gate(path=FLAG_PATH, boot=None):
    """Decide at start-up whether VoiceClip may run.

    Returns "closed" (the caller must exit 0), "stale" (a flag from before the
    last boot was removed, run) or "open" (no flag, run)."""
    if not os.path.exists(path):
        return "open"
    if flag_predates_boot(path, boot):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        _log("start: closed flag predates the last boot, removed it; starting")
        return "stale"
    _log(f"start: closed on purpose ({path}); exiting 0 so nothing restarts it")
    return "closed"


def exit_if_closed():
    """The single gate main.py calls first. Exit 0 while closed on purpose."""
    if startup_gate() == "closed":
        raise SystemExit(0)

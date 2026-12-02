"""The "closed on purpose" flag (Jarvis #1107).

Two jobs keep VoiceClip alive: launchd's KeepAlive and the watchdog. Neither can
tell a crash from a deliberate quit, so a Quit from the menu came back within
minutes. One flag file, ~/.voice-clip/closed, now means "Riaan closed it on
purpose". VoiceClip itself refuses to run while the flag is there, so whatever
starts it (launchd, the watchdog, a kickstart, the Mac guard) gets the same
answer: exit 0, which the launcher mirrors, so launchd leaves it down.

The flag does not survive a restart of the Mac. A flag older than the last boot
is removed at start-up, and VoiceClip runs.

Opening VoiceClip by hand while it is closed reopens it (fix round 2). macOS did
not show the SwiftBar reopen item on Riaan's Mac, so the natural way back is to
open "VoiceClip Launcher" from Spotlight, Finder or the Dock. The gate tells that
start from a launchd one by XPC_SERVICE_NAME, which the launcher passes on to
python unchanged. Measured on 2 Dec 2026: the job's python has
XPC_SERVICE_NAME=com.riaanfourie.voiceclip; an app opened through LaunchServices
(`open -a`, the path Spotlight, Finder and the Dock use) has XPC_SERVICE_NAME=0.
A start by hand removes the flag, kickstarts the launchd job so VoiceClip runs
under launchd (KeepAlive, the watchdog's kickstart), and exits 0. If the variable
is missing or empty, the start cannot be placed, and the gate stays closed.

This module is imported by main.py BEFORE the heavy imports (rumps, AppKit, the
speech model), so it must stay stdlib-only. utils is stdlib-only too.
"""

import os
import re
import shutil
import subprocess
import time

from utils import STATE_DIR, _log

FLAG_PATH = os.path.join(STATE_DIR, "closed")

# The launchd job that runs VoiceClip (scripts/install-launcher.sh). launchd sets
# XPC_SERVICE_NAME to this label for every process the job starts.
JOB_LABEL = "com.riaanfourie.voiceclip"

_SEC_RE = re.compile(r"sec = (\d+)")


def boot_time():
    """The last boot as a Unix timestamp, from `sysctl kern.boottime`.

    Returns None if it cannot be read. The caller then treats the flag as valid:
    staying closed is the safer answer, and opening VoiceClip by hand still
    reopens it."""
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


def started_by_hand(service_name):
    """True only if XPC_SERVICE_NAME proves a start outside the launchd job.

    The job's label means launchd started it. A missing or empty value proves
    nothing, so it is not a start by hand: the gate fails closed."""
    if not service_name:
        return False
    return service_name != JOB_LABEL


def kickstart_job():
    """Ask launchd to start the VoiceClip job. True if launchctl said yes.

    No -k: the job is down while closed, and if it is somehow up already it is
    left alone. launchctl is looked up on PATH so the tests can stub it."""
    launchctl = shutil.which("launchctl") or "/bin/launchctl"
    try:
        rc = subprocess.run(
            [launchctl, "kickstart", f"gui/{os.getuid()}/{JOB_LABEL}"],
            capture_output=True, timeout=10,
        ).returncode
    except Exception as e:
        _log(f"start: launchctl kickstart failed: {e}")
        return False
    if rc != 0:
        _log(f"start: launchctl kickstart {JOB_LABEL} failed rc={rc}; "
             "the watchdog relaunches within its next polls")
    return rc == 0


def _remove(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def startup_gate(path=FLAG_PATH, boot=None, service_name=None, kickstart=None):
    """Decide at start-up whether VoiceClip may run.

    Returns one of:
      "open"      no flag, run
      "stale"     a flag from before the last boot was removed, run
      "closed"    closed on purpose and started by the launchd job (or the
                  start cannot be placed): the caller must exit 0
      "reopened"  closed on purpose but opened by hand: the flag was removed and
                  the launchd job kickstarted; the caller must exit 0 so only
                  the job's copy runs

    service_name defaults to $XPC_SERVICE_NAME, kickstart to kickstart_job."""
    if not os.path.exists(path):
        return "open"
    if flag_predates_boot(path, boot):
        _remove(path)
        _log("start: closed flag predates the last boot, removed it; starting")
        return "stale"
    if service_name is None:
        service_name = os.environ.get("XPC_SERVICE_NAME", "")
    if started_by_hand(service_name):
        _remove(path)
        _log(f"start: opened by hand while closed (XPC_SERVICE_NAME={service_name}); "
             f"removed the flag, kickstarting {JOB_LABEL}, exiting 0")
        (kickstart or kickstart_job)()
        return "reopened"
    _log(f"start: closed on purpose ({path}, XPC_SERVICE_NAME={service_name or 'unset'}); "
         "exiting 0 so nothing restarts it")
    return "closed"


def exit_if_closed():
    """The single gate main.py calls first. Exit 0 while closed on purpose, and
    after handing a start by hand over to the launchd job."""
    if startup_gate() in ("closed", "reopened"):
        raise SystemExit(0)

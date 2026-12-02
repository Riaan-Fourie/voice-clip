"""Quit stays closed (Jarvis #1107).

One flag file, ~/.voice-clip/closed, means "closed on purpose". VoiceClip refuses
to run while it is there, a flag from before the last boot is removed at start-up,
and Quit in the menu writes it. HOME is a temp folder here (conftest.py), so
nothing touches the live app's state.
"""
import os
import subprocess
import sys
import time
from unittest import mock

import pytest

import closed_flag
import utils

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def flag(tmp_path):
    return str(tmp_path / "closed")


def _age(path, seconds):
    t = time.time() - seconds
    os.utime(path, (t, t))


# --- the boot-time rule -------------------------------------------------------

def test_no_flag_means_open(flag):
    assert closed_flag.startup_gate(flag, boot=0) == "open"
    assert not closed_flag.is_closed(flag, boot=0)


def test_flag_since_boot_means_closed(flag):
    closed_flag.write_flag("test", path=flag)
    boot = int(time.time()) - 3600  # booted an hour ago, flag written now
    assert closed_flag.is_closed(flag, boot=boot)
    assert closed_flag.startup_gate(flag, boot=boot) == "closed"
    assert os.path.exists(flag), "a valid flag must stay until Riaan opens VoiceClip"


def test_flag_from_before_boot_is_removed_and_voiceclip_runs(flag):
    closed_flag.write_flag("test", path=flag)
    _age(flag, 7200)                 # written two hours ago
    boot = int(time.time()) - 600    # the Mac restarted ten minutes ago
    assert not closed_flag.is_closed(flag, boot=boot)
    assert closed_flag.startup_gate(flag, boot=boot) == "stale"
    assert not os.path.exists(flag)


def test_unknown_boot_time_keeps_the_flag(flag):
    closed_flag.write_flag("test", path=flag)
    with mock.patch.object(closed_flag, "boot_time", return_value=None):
        assert closed_flag.is_closed(flag)
        assert closed_flag.startup_gate(flag) == "closed"


def test_boot_time_reads_sysctl():
    fake = mock.Mock(stdout="{ sec = 1795704880, usec = 370264 } Thu Nov 26 16:54:40 2026\n")
    with mock.patch.object(closed_flag.subprocess, "run", return_value=fake):
        assert closed_flag.boot_time() == 1795704880


def test_boot_time_unreadable_is_none():
    with mock.patch.object(closed_flag.subprocess, "run", side_effect=OSError("no sysctl")):
        assert closed_flag.boot_time() is None


def test_real_boot_time_is_in_the_past():
    boot = closed_flag.boot_time()
    assert boot is not None and 0 < boot < time.time()


def test_flag_lives_in_the_state_dir():
    assert closed_flag.FLAG_PATH == os.path.join(utils.STATE_DIR, "closed")


def test_exit_if_closed_exits_zero(flag):
    with mock.patch.object(closed_flag, "startup_gate", return_value="closed"):
        with pytest.raises(SystemExit) as exc:
            closed_flag.exit_if_closed()
    assert exc.value.code == 0


def test_exit_if_closed_runs_when_open():
    for answer in ("open", "stale"):
        with mock.patch.object(closed_flag, "startup_gate", return_value=answer):
            closed_flag.exit_if_closed()  # no exit


# --- the start-up gate, as launchd runs it -----------------------------------

def _run_main_with_heavy_imports_blocked(home):
    """Run main.py as __main__, the way the launcher does, with the heavy modules
    made unimportable. If the gate let VoiceClip through, `import rumps` would
    fail at once with a non-zero exit, so this can never start a second app or
    load the speech model."""
    code = (
        "import sys, runpy\n"
        "for m in ('rumps', 'AppKit', 'transcriber', 'parakeet_mlx', 'mlx', 'mlx.core'):\n"
        "    sys.modules[m] = None\n"
        "sys.argv = ['main.py']\n"
        "runpy.run_path('main.py', run_name='__main__')\n"
    )
    env = dict(os.environ, HOME=home)
    start = time.monotonic()
    proc = subprocess.run([sys.executable, "-c", code], cwd=REPO, env=env,
                          capture_output=True, text=True, timeout=30)
    return proc, time.monotonic() - start


def test_main_exits_zero_within_5s_when_closed_and_never_loads_the_model(tmp_path):
    home = str(tmp_path)
    state = os.path.join(home, ".voice-clip")
    os.makedirs(state)
    with open(os.path.join(state, "closed"), "w") as fh:
        fh.write("closed on purpose: test\n")

    proc, took = _run_main_with_heavy_imports_blocked(home)

    assert proc.returncode == 0, proc.stderr
    assert took < 5, f"took {took:.1f}s"
    log = open(os.path.join(state, "voiceclip-debug.log")).read()
    assert "closed on purpose" in log
    assert "starting VoiceClipApp" not in log
    assert os.path.exists(os.path.join(state, "closed"))
    assert not os.path.exists(os.path.join(state, "voiceclip.pid")), \
        "the gate must run before the single-instance lock"


def test_main_goes_past_the_gate_when_not_closed(tmp_path):
    """The control case: with no flag, main.py goes on to the heavy imports
    (blocked here, so it fails there). Proves the test above passes because of
    the gate, not because main.py exits early for another reason."""
    home = str(tmp_path)
    proc, _ = _run_main_with_heavy_imports_blocked(home)
    assert proc.returncode != 0
    assert "rumps" in proc.stderr


# --- Quit in the menu --------------------------------------------------------

@pytest.fixture
def app():
    """A VoiceClipApp with recorder/transcriber/hotkey/overlay stubbed out."""
    import main

    with mock.patch.object(main, "Recorder", return_value=mock.Mock()), \
         mock.patch.object(main, "Transcriber", return_value=mock.Mock(get_failed_count=lambda: 0)), \
         mock.patch.object(main, "HotkeyListener", return_value=mock.Mock()), \
         mock.patch.object(main, "RecordingOverlay", return_value=mock.Mock()), \
         mock.patch.object(main.threading, "Thread", return_value=mock.Mock()):
        a = main.VoiceClipApp()
    return a


def test_rumps_default_quit_is_replaced(app):
    """rumps forces its own Quit item's callback to quit_application, which
    skips the flag. It must be gone, and our Quit must be the last item."""
    assert app.quit_button is None
    keys = list(app.menu.keys())
    assert keys.count("Quit") == 1
    assert keys[-1] == "Quit"
    assert app.menu["Quit"].callback == app._on_quit


def test_quit_writes_the_flag_then_quits(app):
    import main
    order = []
    with mock.patch.object(main.closed_flag, "write_flag",
                           side_effect=lambda reason: order.append("flag")), \
         mock.patch.object(main.rumps, "quit_application",
                           side_effect=lambda *a: order.append("quit")):
        app._on_quit(None)
    assert order == ["flag", "quit"]


def test_quit_really_writes_the_flag_file(app):
    import main
    if os.path.exists(closed_flag.FLAG_PATH):
        os.remove(closed_flag.FLAG_PATH)
    with mock.patch.object(main.rumps, "quit_application") as quit_app:
        app._on_quit(None)
    quit_app.assert_called_once()
    assert closed_flag.is_closed()
    os.remove(closed_flag.FLAG_PATH)


def test_quit_still_quits_if_the_flag_cannot_be_written(app):
    import main
    with mock.patch.object(main.closed_flag, "write_flag", side_effect=OSError("disk full")), \
         mock.patch.object(main.rumps, "quit_application") as quit_app:
        app._on_quit(None)
    quit_app.assert_called_once()

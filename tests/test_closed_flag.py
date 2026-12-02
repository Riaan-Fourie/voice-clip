"""Quit stays closed (Jarvis #1107).

One flag file, ~/.voice-clip/closed, means "closed on purpose". VoiceClip refuses
to run while it is there, a flag from before the last boot is removed at start-up,
and Quit in the menu writes it. Opening VoiceClip by hand while closed reopens it
under the launchd job. HOME is a temp folder here (conftest.py), so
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


def test_exit_if_closed_exits_zero_after_a_reopen():
    with mock.patch.object(closed_flag, "startup_gate", return_value="reopened"):
        with pytest.raises(SystemExit) as exc:
            closed_flag.exit_if_closed()
    assert exc.value.code == 0


# --- opened by hand while closed (fix round 2) --------------------------------

def test_launchd_start_while_closed_stays_closed(flag):
    closed_flag.write_flag("test", path=flag)
    kick = mock.Mock()
    assert closed_flag.startup_gate(flag, boot=0, service_name=LABEL, kickstart=kick) == "closed"
    assert os.path.exists(flag)
    kick.assert_not_called()


def test_start_by_hand_while_closed_removes_flag_and_kickstarts(flag):
    closed_flag.write_flag("test", path=flag)
    kick = mock.Mock(return_value=True)
    assert closed_flag.startup_gate(flag, boot=0, service_name="0", kickstart=kick) == "reopened"
    assert not os.path.exists(flag)
    kick.assert_called_once_with()


def test_start_from_a_terminal_counts_as_by_hand(flag):
    closed_flag.write_flag("test", path=flag)
    kick = mock.Mock(return_value=True)
    name = "application.com.microsoft.VSCode.76505020.76505027"
    assert closed_flag.startup_gate(flag, boot=0, service_name=name, kickstart=kick) == "reopened"
    kick.assert_called_once_with()


@pytest.mark.parametrize("value", ["", None])
def test_missing_xpc_service_name_fails_closed(flag, monkeypatch, value):
    closed_flag.write_flag("test", path=flag)
    monkeypatch.delenv("XPC_SERVICE_NAME", raising=False)
    kick = mock.Mock()
    assert closed_flag.startup_gate(flag, boot=0, service_name=value, kickstart=kick) == "closed"
    assert os.path.exists(flag)
    kick.assert_not_called()


def test_service_name_defaults_to_the_environment(flag, monkeypatch):
    closed_flag.write_flag("test", path=flag)
    kick = mock.Mock(return_value=True)
    monkeypatch.setenv("XPC_SERVICE_NAME", LABEL)
    assert closed_flag.startup_gate(flag, boot=0, kickstart=kick) == "closed"
    monkeypatch.setenv("XPC_SERVICE_NAME", "0")
    assert closed_flag.startup_gate(flag, boot=0, kickstart=kick) == "reopened"


def test_start_by_hand_without_flag_is_a_plain_start(flag):
    kick = mock.Mock()
    assert closed_flag.startup_gate(flag, boot=0, service_name="0", kickstart=kick) == "open"
    kick.assert_not_called()


def test_start_by_hand_with_a_pre_boot_flag_just_runs(flag):
    closed_flag.write_flag("test", path=flag)
    _age(flag, 7200)
    kick = mock.Mock()
    boot = int(time.time()) - 600
    assert closed_flag.startup_gate(flag, boot=boot, service_name="0", kickstart=kick) == "stale"
    kick.assert_not_called()


def test_reopen_still_exits_when_kickstart_fails(flag):
    """The flag is gone either way; the watchdog relaunches the job within its
    next polls, so no copy outside launchd is started."""
    closed_flag.write_flag("test", path=flag)
    kick = mock.Mock(return_value=False)
    assert closed_flag.startup_gate(flag, boot=0, service_name="0", kickstart=kick) == "reopened"
    assert not os.path.exists(flag)


def test_kickstart_job_runs_launchctl_on_the_job(tmp_path, monkeypatch):
    calls = tmp_path / "calls"
    stub = tmp_path / "launchctl"
    stub.write_text(f'#!/bin/bash\necho "$*" >> "{calls}"\nexit "${{RC:-0}}"\n')
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("RC", "0")
    assert closed_flag.kickstart_job() is True
    monkeypatch.setenv("RC", "113")
    assert closed_flag.kickstart_job() is False
    assert calls.read_text().splitlines() == [f"kickstart gui/{os.getuid()}/{LABEL}"] * 2


def test_exit_if_closed_runs_when_open():
    for answer in ("open", "stale"):
        with mock.patch.object(closed_flag, "startup_gate", return_value=answer):
            closed_flag.exit_if_closed()  # no exit


# --- the start-up gate, as launchd runs it -----------------------------------

LABEL = "com.riaanfourie.voiceclip"
_KEEP = object()


def _run_main_with_heavy_imports_blocked(home, xpc=LABEL):
    """Run main.py as __main__, the way the launcher does, with the heavy modules
    made unimportable. If the gate let VoiceClip through, `import rumps` would
    fail at once with a non-zero exit, so this can never start a second app or
    load the speech model.

    xpc is the XPC_SERVICE_NAME the process sees: the job label (launchd), any
    other value (a start by hand), or None (unset). launchctl is a stub that
    records its arguments in <home>/launchctl.calls, so a reopen never reaches
    the real launchd."""
    stub_dir = os.path.join(home, "bin")
    os.makedirs(stub_dir, exist_ok=True)
    stub = os.path.join(stub_dir, "launchctl")
    with open(stub, "w") as fh:
        fh.write(f'#!/bin/bash\necho "$*" >> "{home}/launchctl.calls"\nexit 0\n')
    os.chmod(stub, 0o755)
    code = (
        "import sys, runpy\n"
        "for m in ('rumps', 'AppKit', 'transcriber', 'parakeet_mlx', 'mlx', 'mlx.core'):\n"
        "    sys.modules[m] = None\n"
        "sys.argv = ['main.py']\n"
        "runpy.run_path('main.py', run_name='__main__')\n"
    )
    env = dict(os.environ, HOME=home, PATH=stub_dir + os.pathsep + os.environ["PATH"])
    env.pop("XPC_SERVICE_NAME", None)
    if xpc is not None:
        env["XPC_SERVICE_NAME"] = xpc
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
    assert not os.path.exists(os.path.join(home, "launchctl.calls")), \
        "a start by the launchd job while closed must not kickstart anything"


def _closed_home(tmp_path):
    home = str(tmp_path)
    state = os.path.join(home, ".voice-clip")
    os.makedirs(state)
    with open(os.path.join(state, "closed"), "w") as fh:
        fh.write("closed on purpose: test\n")
    return home, state


def _calls(home):
    try:
        return open(os.path.join(home, "launchctl.calls")).read().splitlines()
    except FileNotFoundError:
        return []


def test_main_opened_by_hand_while_closed_reopens_under_launchd(tmp_path):
    """Spotlight, Finder and the Dock start the launcher through LaunchServices,
    which gives XPC_SERVICE_NAME=0 (measured on 2 Dec 2026)."""
    home, state = _closed_home(tmp_path)
    proc, took = _run_main_with_heavy_imports_blocked(home, xpc="0")
    assert proc.returncode == 0, proc.stderr
    assert took < 5, f"took {took:.1f}s"
    assert not os.path.exists(os.path.join(state, "closed")), "the flag must be gone"
    assert _calls(home) == [f"kickstart gui/{os.getuid()}/{LABEL}"]
    log = open(os.path.join(state, "voiceclip-debug.log")).read()
    assert "opened by hand while closed" in log
    assert "starting VoiceClipApp" not in log, "only the job's copy may run"
    assert not os.path.exists(os.path.join(state, "voiceclip.pid"))


def test_main_closed_with_xpc_service_name_missing_stays_closed(tmp_path):
    """Fail closed: a start that cannot be placed is not a start by hand."""
    home, state = _closed_home(tmp_path)
    proc, took = _run_main_with_heavy_imports_blocked(home, xpc=None)
    assert proc.returncode == 0, proc.stderr
    assert took < 5
    assert os.path.exists(os.path.join(state, "closed"))
    assert _calls(home) == []


def test_main_closed_with_xpc_service_name_empty_stays_closed(tmp_path):
    home, state = _closed_home(tmp_path)
    proc, _ = _run_main_with_heavy_imports_blocked(home, xpc="")
    assert proc.returncode == 0, proc.stderr
    assert os.path.exists(os.path.join(state, "closed"))
    assert _calls(home) == []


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

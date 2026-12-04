"""The Mascot submenu inside the app (Jarvis #1169). Heavy deps (model,
CGEventTap, overlay window) are mocked, like test_lock_mode.

The submenu is "Evolve to Raichu (Thunder Stone)", enabled while recordings
start as Pikachu, and "Devolve to Pikachu", enabled while they start as Raichu.
Each acts on one click, with no confirmation, and is saved."""
import json
import os
from unittest import mock

import pytest

import mascots
import utils


def _build_app():
    import main
    with mock.patch.object(main, "Recorder", return_value=mock.Mock(mic_preference="airpods")), \
         mock.patch.object(main, "Transcriber", return_value=mock.Mock(get_failed_count=lambda: 0)), \
         mock.patch.object(main, "HotkeyListener", return_value=mock.Mock()), \
         mock.patch.object(main, "RecordingOverlay", return_value=mock.Mock()) as ov_cls, \
         mock.patch.object(main.threading, "Thread", return_value=mock.Mock()):
        a = main.VoiceClipApp()
    a.overlay_cls = ov_cls
    a._notify = mock.Mock()
    a.transcriber = mock.Mock()
    return a


@pytest.fixture
def app():
    if os.path.exists(utils.SETTINGS_PATH):
        os.remove(utils.SETTINGS_PATH)
    yield _build_app()
    if os.path.exists(utils.SETTINGS_PATH):
        os.remove(utils.SETTINGS_PATH)


def _menu(app):
    """What Riaan sees: which item is clickable (no callback = greyed out)."""
    return {
        "items": list(app.menu["Mascot"].keys()),
        "evolve": app._evolve_item.callback is not None,
        "devolve": app._devolve_item.callback is not None,
    }


def _saved():
    with open(utils.SETTINGS_PATH) as f:
        return json.load(f)


def test_mascot_submenu_has_evolve_and_devolve_and_no_progress_line(app):
    keys = list(app.menu.keys())
    assert keys.index("Mascot") == keys.index("Transition") + 1
    m = _menu(app)
    assert m["items"] == ["Evolve to Raichu (Thunder Stone)", "Devolve to Pikachu"]
    assert m["evolve"] and not m["devolve"]
    assert not app._evolve_item.hidden and not app._devolve_item.hidden


def test_recordings_start_as_pikachu_by_default(app):
    app.overlay_cls.assert_called_once_with(start_as="pikachu")


def test_overlay_starts_as_the_saved_choice():
    utils.save_settings({"mascot_stage": "raichu"})
    try:
        a = _build_app()
        a.overlay_cls.assert_called_once_with(start_as="raichu")
        m = _menu(a)
        assert m["devolve"] and not m["evolve"]
    finally:
        os.remove(utils.SETTINGS_PATH)


def test_dictations_no_longer_count_or_write_settings(app):
    import main
    app.transcriber.transcribe.return_value = ("hello world", None)
    with mock.patch("main._copy_to_clipboard"), mock.patch("main._paste_from_clipboard"), \
         mock.patch.object(main.threading, "Timer"):
        for _ in range(3):
            app._do_transcribe(b"x" * 2000)
    assert not os.path.exists(utils.SETTINGS_PATH)
    app.overlay.play_evolution.assert_not_called()


def test_evolve_is_one_click_saves_and_plays_the_animation(app):
    app._on_evolve()
    app.overlay.play_evolution.assert_called_once_with("pikachu", "raichu")
    assert _saved() == {"mascot_stage": "raichu"}
    m = _menu(app)
    assert m["devolve"] and not m["evolve"]


def test_evolve_on_raichu_does_nothing(app):
    app._on_evolve()
    app._on_evolve()
    app.overlay.play_evolution.assert_called_once()


def test_devolve_is_one_click_and_saves_pikachu(app):
    app._on_evolve()
    app._on_devolve()
    app.overlay.set_start_mascot.assert_called_once_with("pikachu")
    assert _saved()["mascot_stage"] == "pikachu"
    m = _menu(app)
    assert m["evolve"] and not m["devolve"]


def test_no_confirmation_on_either_click(app):
    import rumps
    with mock.patch.object(rumps, "alert") as alert, \
         mock.patch.object(rumps, "Window") as window:
        app._on_evolve()
        app._on_devolve()
    alert.assert_not_called()
    window.assert_not_called()


def test_devolve_on_pikachu_does_nothing(app):
    app._on_devolve()
    app.overlay.set_start_mascot.assert_not_called()


def test_a_broken_settings_file_never_breaks_a_menu_click(app):
    with mock.patch("mascots.apply", side_effect=OSError("disk full")):
        app._on_evolve()
        app._on_devolve()
    app.overlay.play_evolution.assert_not_called()
    app.overlay.set_start_mascot.assert_not_called()


# --- "talking" is recording time, hands-free lock included -----------------------

def test_a_hands_free_recording_runs_the_same_overlay_clock(app):
    """The 10 s clock starts at overlay.show(); a locked recording shows it too."""
    app.recorder.last_device_name = "TestMic"
    app._on_hotkey_toggle()                       # start locked
    app.overlay.show.assert_called_once()


def test_promoting_a_hold_to_locked_keeps_the_clock_running(app):
    """A hold promoted to hands-free is one recording: no second show(), so the
    clock is not reset and Pikachu still evolves 10 s after the press."""
    app.recorder.last_device_name = "TestMic"
    app._on_hotkey_press()
    app._on_hotkey_toggle()                       # promote hold -> locked
    app.overlay.show.assert_called_once()
    app.overlay.hide.assert_not_called()

"""The Mascot submenu and the dictation counter inside the app (Jarvis #1169).
Heavy deps (model, CGEventTap, overlay window) are mocked, like test_lock_mode."""
import os
from unittest import mock

import pytest

import mascots
import utils


@pytest.fixture
def app():
    import main

    if os.path.exists(utils.SETTINGS_PATH):
        os.remove(utils.SETTINGS_PATH)
    with mock.patch.object(main, "Recorder", return_value=mock.Mock(mic_preference="airpods")), \
         mock.patch.object(main, "Transcriber", return_value=mock.Mock(get_failed_count=lambda: 0)), \
         mock.patch.object(main, "HotkeyListener", return_value=mock.Mock()), \
         mock.patch.object(main, "RecordingOverlay", return_value=mock.Mock()) as ov_cls, \
         mock.patch.object(main.threading, "Thread", return_value=mock.Mock()):
        a = main.VoiceClipApp()
    a.overlay_cls = ov_cls
    a._notify = mock.Mock()
    a.transcriber = mock.Mock()
    yield a
    if os.path.exists(utils.SETTINGS_PATH):
        os.remove(utils.SETTINGS_PATH)


def _dictate(app, text="hello world"):
    import main
    app.transcriber.transcribe.return_value = (text, None)
    with mock.patch("main._copy_to_clipboard"), mock.patch("main._paste_from_clipboard"), \
         mock.patch.object(main.threading, "Timer"):
        app._do_transcribe(b"x" * 2000)


def _menu(app):
    m = app.menu["Mascot"]
    return {
        "progress": app._mascot_progress_item.title,
        "stone": not app._thunder_stone_item.hidden,
        "back": not app._back_to_pikachu_item.hidden,
        "keys": list(m.keys()),
    }


def test_mascot_submenu_sits_with_the_other_settings(app):
    keys = list(app.menu.keys())
    assert keys.index("Mascot") == keys.index("Transition") + 1
    m = _menu(app)
    assert m["progress"] == "Pikachu: 0 / 1,000 dictations to evolve"
    assert m["stone"] and not m["back"]
    assert app._mascot_progress_item.callback is None     # a greyed-out line


def test_overlay_starts_with_the_saved_mascot():
    import main
    utils.save_settings({"mascot_stage": "raichu", "dictation_count": 1200})
    try:
        with mock.patch.object(main, "Recorder", return_value=mock.Mock()), \
             mock.patch.object(main, "Transcriber", return_value=mock.Mock(get_failed_count=lambda: 0)), \
             mock.patch.object(main, "HotkeyListener", return_value=mock.Mock()), \
             mock.patch.object(main, "RecordingOverlay", return_value=mock.Mock()) as ov_cls, \
             mock.patch.object(main.threading, "Thread", return_value=mock.Mock()):
            a = main.VoiceClipApp()
        ov_cls.assert_called_once_with(mascot="raichu")
        assert _menu(a)["progress"] == "Raichu: evolved (1,200 dictations)"
        assert _menu(a)["back"] and not _menu(a)["stone"]
    finally:
        os.remove(utils.SETTINGS_PATH)


def test_each_dictation_with_words_counts(app):
    _dictate(app)
    _dictate(app)
    assert mascots.current().count == 2
    assert _menu(app)["progress"] == "Pikachu: 2 / 1,000 dictations to evolve"


def test_a_dictation_without_words_does_not_count(app):
    _dictate(app, "!")
    assert mascots.current().count == 0


def test_a_failed_transcription_does_not_count(app):
    app.transcriber.transcribe.return_value = (None, "model error")
    with mock.patch("main.threading.Timer"):
        app._do_transcribe(b"x" * 2000)
    assert mascots.current().count == 0


def test_the_thousandth_dictation_plays_the_evolution(app):
    utils.save_settings({"dictation_count": 999})
    _dictate(app)
    app.overlay.play_evolution.assert_called_once_with("pikachu", "raichu")
    assert mascots.current().stage == "raichu"
    assert _menu(app)["back"] and not _menu(app)["stone"]
    _dictate(app)                                   # and only once
    app.overlay.play_evolution.assert_called_once()


def test_a_broken_settings_write_never_breaks_the_dictation(app):
    with mock.patch("mascots.save_settings", side_effect=OSError("disk full")), \
         mock.patch("mascots.apply", side_effect=OSError("disk full")):
        _dictate(app)                               # no exception escapes
    app.overlay.play_evolution.assert_not_called()


def test_thunder_stone_evolves_now(app):
    app._on_thunder_stone()
    app.overlay.play_evolution.assert_called_once_with("pikachu", "raichu")
    assert mascots.current().stage == "raichu"
    assert _menu(app)["progress"] == "Raichu: evolved (0 dictations)"


def test_back_to_pikachu(app):
    app._on_thunder_stone()
    app._on_back_to_pikachu()
    app.overlay.set_mascot.assert_called_once_with("pikachu")
    assert mascots.current().stage == "pikachu"
    m = _menu(app)
    assert m["stone"] and not m["back"]
    assert m["progress"] == "Pikachu: 0 / 1,000 dictations to evolve"


def test_menu_callbacks_are_wired(app):
    assert app._thunder_stone_item.callback == app._on_thunder_stone
    assert app._back_to_pikachu_item.callback == app._on_back_to_pikachu


def test_a_broken_settings_file_never_breaks_a_menu_click(app):
    with mock.patch("mascots.apply", side_effect=OSError("disk full")):
        app._on_thunder_stone()
        app._on_back_to_pikachu()
    app.overlay.play_evolution.assert_not_called()
    app.overlay.set_mascot.assert_not_called()

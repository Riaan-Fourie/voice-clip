"""The Mascot submenu and the dictation counter inside the app (Jarvis #1169).
Heavy deps (model, CGEventTap, overlay window) are mocked, like test_lock_mode.

The submenu is: the progress line, "Evolve to Raichu (Thunder Stone)" (enabled
while Pikachu) and "Devolve to Pikachu" (enabled while Raichu). Each acts on one
click, with no confirmation."""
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


def _dictate(app, text="hello world"):
    import main
    app.transcriber.transcribe.return_value = (text, None)
    with mock.patch("main._copy_to_clipboard"), mock.patch("main._paste_from_clipboard"), \
         mock.patch.object(main.threading, "Timer"):
        app._do_transcribe(b"x" * 2000)


def _menu(app):
    """What Riaan sees: the progress line and which action is clickable.
    A rumps item with no callback is greyed out."""
    return {
        "items": list(app.menu["Mascot"].keys()),
        "progress": app._mascot_progress_item.title,
        "evolve": app._evolve_item.callback is not None,
        "devolve": app._devolve_item.callback is not None,
    }


def _saved():
    with open(utils.SETTINGS_PATH) as f:
        return json.load(f)


# --- the menu --------------------------------------------------------------

def test_mascot_submenu_has_progress_evolve_and_devolve(app):
    keys = list(app.menu.keys())
    assert keys.index("Mascot") == keys.index("Transition") + 1
    m = _menu(app)
    assert m["items"] == ["Pikachu: 0 / 1,000 dictations to evolve",
                          "Evolve to Raichu (Thunder Stone)",
                          "Devolve to Pikachu"]
    assert m["evolve"] and not m["devolve"]
    assert app._mascot_progress_item.callback is None     # a greyed-out line
    assert not app._evolve_item.hidden and not app._devolve_item.hidden


def test_overlay_starts_with_the_saved_mascot():
    utils.save_settings({"mascot_stage": "raichu", "dictation_count": 1200})
    try:
        a = _build_app()
        a.overlay_cls.assert_called_once_with(mascot="raichu")
        m = _menu(a)
        assert m["progress"] == "Raichu: evolved (1,200 dictations)"
        assert m["devolve"] and not m["evolve"]
    finally:
        os.remove(utils.SETTINGS_PATH)


# --- counting ----------------------------------------------------------------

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
    m = _menu(app)
    assert m["devolve"] and not m["evolve"]
    _dictate(app)                                   # and only once
    app.overlay.play_evolution.assert_called_once()


def test_a_broken_settings_write_never_breaks_the_dictation(app):
    with mock.patch("mascots.apply", side_effect=OSError("disk full")):
        _dictate(app)                               # no exception escapes
    app.overlay.play_evolution.assert_not_called()


# --- Evolve to Raichu (Thunder Stone) -------------------------------------------

def test_evolve_is_one_click_and_plays_the_animation(app):
    app._on_evolve()
    app.overlay.play_evolution.assert_called_once_with("pikachu", "raichu")
    assert _saved()["mascot_stage"] == "raichu"
    m = _menu(app)
    assert m["progress"] == "Raichu: evolved (0 dictations)"
    assert m["devolve"] and not m["evolve"]


def test_evolve_on_raichu_does_nothing(app):
    app._on_evolve()
    app._on_evolve()
    app.overlay.play_evolution.assert_called_once()


# --- Devolve to Pikachu (owner request, 4 Dec) ------------------------------------

def test_devolve_is_one_click_and_persists_pikachu(app):
    """(2) One click devolves at once, no dialog, and mascot_stage is saved."""
    app._on_evolve()
    app._on_devolve()
    app.overlay.set_mascot.assert_called_once_with("pikachu")
    assert _saved()["mascot_stage"] == "pikachu"
    assert mascots.current().stage == "pikachu"
    m = _menu(app)
    assert m["evolve"] and not m["devolve"]
    assert m["progress"] == "Pikachu: 0 / 1,000 dictations to evolve"


def test_devolve_shows_no_confirmation(app):
    """(2) No dialog of any kind on the way."""
    import rumps
    app._on_evolve()
    with mock.patch.object(rumps, "alert") as alert, \
         mock.patch.object(rumps, "Window") as window:
        app._on_devolve()
    alert.assert_not_called()
    window.assert_not_called()
    assert mascots.current().stage == "pikachu"


@pytest.mark.parametrize("how", ["thunder stone", "1,000 dictations"])
def test_devolve_is_enabled_however_raichu_came_about(app, how):
    """(3) Enabled whenever the mascot is Raichu."""
    if how == "thunder stone":
        app._on_evolve()
    else:
        utils.save_settings({"dictation_count": 999})
        _dictate(app)
    assert mascots.current().stage == "raichu"
    assert _menu(app)["devolve"]
    assert app._devolve_item.callback == app._on_devolve
    app._on_devolve()
    assert _saved()["mascot_stage"] == "pikachu"


def test_after_devolving_the_next_dictation_does_not_re_evolve(app):
    """(4) Evolved at 1,000 and devolved: the count is still past 1,000, but
    the next dictations must not evolve it straight back."""
    utils.save_settings({"dictation_count": 999})
    _dictate(app)                                     # 1,000th: evolves
    app._on_devolve()
    app.overlay.play_evolution.reset_mock()
    for _ in range(20):
        _dictate(app)
    app.overlay.play_evolution.assert_not_called()
    assert mascots.current().stage == "pikachu"
    assert _menu(app)["progress"] == "Pikachu: 20 / 1,000 dictations to evolve"


def test_after_devolving_another_thousand_evolves_again(app):
    """(4) ... it evolves again after another 1,000 from the devolve point."""
    utils.save_settings({"dictation_count": 1500, "mascot_stage": "raichu",
                         "evolve_at": 1000})
    app._refresh_mascot_menu(mascots.current())
    app._on_devolve()                                 # devolve at 1,500
    assert _saved()["evolve_at"] == 2500
    utils.save_settings({**_saved(), "dictation_count": 2498})
    _dictate(app)                                     # 2,499: not yet
    app.overlay.play_evolution.assert_not_called()
    _dictate(app)                                     # 2,500: evolves
    app.overlay.play_evolution.assert_called_once_with("pikachu", "raichu")


def test_after_devolving_the_thunder_stone_evolves_at_once(app):
    """(4) ... or at once by the Thunder Stone."""
    app._on_evolve()
    app._on_devolve()
    app.overlay.play_evolution.reset_mock()
    app._on_evolve()
    app.overlay.play_evolution.assert_called_once_with("pikachu", "raichu")
    assert _saved()["mascot_stage"] == "raichu"


def test_devolve_on_pikachu_does_nothing(app):
    app._on_devolve()
    app.overlay.set_mascot.assert_not_called()


def test_a_broken_settings_file_never_breaks_a_menu_click(app):
    with mock.patch("mascots.apply", side_effect=OSError("disk full")):
        app._on_evolve()
        app._on_devolve()
    app.overlay.play_evolution.assert_not_called()
    app.overlay.set_mascot.assert_not_called()

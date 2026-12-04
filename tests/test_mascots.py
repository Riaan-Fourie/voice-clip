"""Which mascot a recording starts as (Jarvis #1169): the two menu clicks, the
saved choice and the menu state. Pure logic, no AppKit. The 10 s evolution
inside a recording is the overlay's, tested in test_evolution_overlay.py."""

import json
import os
import threading

import pytest

import mascots
import utils
from mascots import (
    PIKACHU,
    RAICHU,
    apply,
    devolve,
    evolve_now,
    into_settings,
    menu_state,
    stage_from_settings,
)


@pytest.fixture(autouse=True)
def clean_settings():
    """Each test starts with no settings file (HOME is a temp dir, conftest)."""
    if os.path.exists(utils.SETTINGS_PATH):
        os.remove(utils.SETTINGS_PATH)
    yield


def _saved():
    with open(utils.SETTINGS_PATH) as f:
        return json.load(f)


class TestStage:
    def test_default_is_pikachu(self):
        assert stage_from_settings({}) == PIKACHU

    @pytest.mark.parametrize("bad", ["Raichu", "alolan-raichu", 1, None, True])
    def test_unknown_stage_falls_back_to_pikachu(self, bad):
        assert stage_from_settings({"mascot_stage": bad}) == PIKACHU

    def test_raichu_is_read(self):
        assert stage_from_settings({"mascot_stage": "raichu"}) == RAICHU

    def test_retired_counter_keys_are_ignored(self):
        """The 1,000-dictation build wrote these; they must change nothing."""
        s = {"dictation_count": 5000, "evolve_at": 1000, "mascot_stage": "pikachu"}
        assert stage_from_settings(s) == PIKACHU


class TestClicks:
    def test_thunder_stone_makes_recordings_start_as_raichu(self):
        assert evolve_now(PIKACHU) == (RAICHU, True)

    def test_thunder_stone_on_raichu_does_nothing(self):
        assert evolve_now(RAICHU) == (RAICHU, False)

    def test_devolve_returns_to_the_default(self):
        assert devolve(RAICHU) == (PIKACHU, True)

    def test_devolve_on_pikachu_does_nothing(self):
        assert devolve(PIKACHU) == (PIKACHU, False)


class TestSettingsShape:
    def test_only_the_stage_is_written_and_other_settings_stay(self):
        s = {"mic_preference": "airpods", "transition_mode": "hold"}
        into_settings(RAICHU, s)
        assert s == {"mic_preference": "airpods", "transition_mode": "hold",
                     "mascot_stage": "raichu"}

    def test_a_save_drops_the_retired_counter_keys(self):
        s = {"dictation_count": 12, "evolve_at": 1000, "mic_preference": "auto"}
        into_settings(PIKACHU, s)
        assert s == {"mic_preference": "auto", "mascot_stage": "pikachu"}


class TestPersistence:
    def test_thunder_stone_is_saved(self):
        apply(evolve_now)
        assert _saved() == {"mascot_stage": "raichu"}

    def test_devolve_is_saved(self):
        utils.save_settings({"mascot_stage": "raichu"})
        apply(devolve)
        assert _saved()["mascot_stage"] == "pikachu"

    def test_choice_survives_a_restart(self):
        utils.save_settings({"mic_preference": "macbook"})
        apply(evolve_now)
        assert mascots.current() == RAICHU          # a "restart" reads the file again
        assert utils.load_settings()["mic_preference"] == "macbook"

    def test_counter_keys_from_the_earlier_build_are_cleaned_on_save(self):
        utils.save_settings({"dictation_count": 40, "evolve_at": 1000,
                             "mascot_stage": "raichu", "mic_preference": "auto"})
        apply(devolve)
        assert _saved() == {"mascot_stage": "pikachu", "mic_preference": "auto"}

    def test_no_change_writes_nothing(self):
        writes = []
        apply(devolve, load=lambda: {}, save=writes.append)
        assert writes == []

    def test_quick_successive_clicks_are_not_lost(self):
        def flip():
            for _ in range(25):
                apply(evolve_now)
                apply(devolve)
        threads = [threading.Thread(target=flip) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert mascots.current() == PIKACHU
        assert set(_saved()) == {"mascot_stage"}


class TestMenu:
    def test_pikachu_enables_evolve_only(self):
        m = menu_state(PIKACHU)
        assert m.evolve_enabled and not m.devolve_enabled

    def test_raichu_enables_devolve_only(self):
        m = menu_state(RAICHU)
        assert m.devolve_enabled and not m.evolve_enabled

    def test_labels(self):
        assert mascots.EVOLVE_LABEL == "Evolve to Raichu (Thunder Stone)"
        assert mascots.DEVOLVE_LABEL == "Devolve to Pikachu"

    def test_no_progress_line_any_more(self):
        assert not hasattr(mascots, "progress_label")
        assert not hasattr(mascots, "count_dictation")

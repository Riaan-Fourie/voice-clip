"""Pikachu evolves into Raichu (Jarvis #1169): the counter, the threshold, the
saved state and the menu. Pure logic, no AppKit."""

import json
import threading

import pytest

import mascots
import utils
from mascots import (
    EVOLVE_EVERY,
    PIKACHU,
    RAICHU,
    Progress,
    apply,
    count_dictation,
    devolve,
    evolve_now,
    from_settings,
    into_settings,
    menu_state,
)


@pytest.fixture(autouse=True)
def clean_settings():
    """Each test starts with no settings file (HOME is a temp dir, conftest)."""
    import os
    if os.path.exists(utils.SETTINGS_PATH):
        os.remove(utils.SETTINGS_PATH)
    yield


class TestCounter:
    def test_fresh_start_is_pikachu_at_zero(self):
        p = from_settings({})
        assert p == Progress(count=0, stage=PIKACHU, evolve_at=EVOLVE_EVERY)

    def test_each_dictation_counts_one(self):
        p, evolved = count_dictation(Progress(count=41))
        assert p.count == 42 and not evolved

    def test_raichu_keeps_counting(self):
        p, evolved = count_dictation(Progress(count=1500, stage=RAICHU))
        assert p.count == 1501 and p.stage == RAICHU and not evolved


class TestThreshold:
    def test_threshold_is_one_thousand(self):
        assert EVOLVE_EVERY == 1000

    def test_999th_dictation_does_not_evolve(self):
        p, evolved = count_dictation(Progress(count=998))
        assert p.count == 999 and p.stage == PIKACHU and not evolved

    def test_1000th_dictation_evolves_once(self):
        p, evolved = count_dictation(Progress(count=999))
        assert p.count == 1000 and p.stage == RAICHU and evolved
        p, evolved = count_dictation(p)
        assert p.stage == RAICHU and not evolved

    def test_a_count_already_past_the_threshold_evolves_on_the_next(self):
        """A hand-edited or stale file past evolve_at still evolves, once."""
        p, evolved = count_dictation(Progress(count=1200, evolve_at=1000))
        assert evolved and p.stage == RAICHU


class TestEvolveAndDevolve:
    def test_thunder_stone_evolves_at_any_count(self):
        p, changed = evolve_now(Progress(count=3))
        assert changed and p.stage == RAICHU and p.count == 3

    def test_thunder_stone_on_raichu_does_nothing(self):
        before = Progress(count=3, stage=RAICHU)
        assert evolve_now(before) == (before, False)

    def test_devolve_rearms_another_thousand_from_the_devolve(self):
        p, changed = devolve(Progress(count=1234, stage=RAICHU))
        assert changed and p.stage == PIKACHU
        assert p.count == 1234                 # lifetime count is kept
        assert p.evolve_at == 1234 + EVOLVE_EVERY
        # the very next dictation must not evolve it straight back
        p, evolved = count_dictation(p)
        assert not evolved and p.stage == PIKACHU

    def test_devolve_then_another_thousand_evolves_again(self):
        p, _ = devolve(Progress(count=1234, stage=RAICHU))
        for _ in range(EVOLVE_EVERY - 1):
            p, evolved = count_dictation(p)
            assert not evolved
        p, evolved = count_dictation(p)
        assert evolved and p.stage == RAICHU and p.count == 2234

    def test_devolve_on_pikachu_does_nothing(self):
        before = Progress(count=5)
        assert devolve(before) == (before, False)

    def test_devolve_after_reaching_a_thousand_never_re_evolves_next(self):
        """Evolved by the count, devolved at once: the count is still past
        1,000, and the next dictations must not evolve it straight back."""
        p, evolved = count_dictation(Progress(count=999))
        assert evolved
        p, _ = devolve(p)
        for _ in range(50):
            p, evolved = count_dictation(p)
            assert not evolved and p.stage == PIKACHU

    def test_thunder_stone_after_a_devolve_evolves_at_once(self):
        p, _ = devolve(Progress(count=1234, stage=RAICHU))
        p, changed = evolve_now(p)
        assert changed and p.stage == RAICHU

    def test_devolve_is_available_however_raichu_came_about(self):
        by_count, _ = count_dictation(Progress(count=999))
        by_stone, _ = evolve_now(Progress(count=3))
        for p in (by_count, by_stone):
            assert menu_state(p).devolve_enabled
            q, changed = devolve(p)
            assert changed and q.stage == PIKACHU


class TestSettingsShape:
    def test_round_trip_keeps_other_settings(self):
        s = {"mic_preference": "airpods", "transition_mode": "hold"}
        into_settings(Progress(count=7, stage=RAICHU, evolve_at=1000), s)
        assert s == {
            "mic_preference": "airpods", "transition_mode": "hold",
            "dictation_count": 7, "mascot_stage": "raichu", "evolve_at": 1000,
        }
        assert from_settings(s) == Progress(count=7, stage=RAICHU, evolve_at=1000)

    @pytest.mark.parametrize("bad", [
        {"dictation_count": -5}, {"dictation_count": "12"}, {"dictation_count": True},
        {"dictation_count": None}, {"dictation_count": 3.5},
    ])
    def test_corrupt_count_falls_back_to_zero(self, bad):
        assert from_settings(bad).count == 0

    def test_whole_float_count_is_accepted(self):
        assert from_settings({"dictation_count": 12.0}).count == 12

    @pytest.mark.parametrize("bad", ["Raichu", "alolan-raichu", 1, None])
    def test_unknown_stage_falls_back_to_pikachu(self, bad):
        assert from_settings({"mascot_stage": bad}).stage == PIKACHU

    @pytest.mark.parametrize("bad", [0, -1, "x", False])
    def test_bad_evolve_at_falls_back_to_one_thousand(self, bad):
        assert from_settings({"evolve_at": bad}).evolve_at == EVOLVE_EVERY


class TestPersistence:
    def test_count_is_saved_to_settings_json(self):
        apply(count_dictation)
        apply(count_dictation)
        with open(utils.SETTINGS_PATH) as f:
            saved = json.load(f)
        assert saved["dictation_count"] == 2
        assert saved["mascot_stage"] == "pikachu"

    def test_evolution_survives_a_restart(self):
        utils.save_settings({"dictation_count": 999, "mic_preference": "macbook"})
        p, evolved = apply(count_dictation)
        assert evolved
        # a "restart" is just reading the file again
        again = mascots.current()
        assert again.stage == RAICHU and again.count == 1000
        assert utils.load_settings()["mic_preference"] == "macbook"

    def test_devolve_survives_a_restart(self):
        utils.save_settings({"dictation_count": 1500, "mascot_stage": "raichu"})
        apply(devolve)
        again = mascots.current()
        assert again.stage == PIKACHU and again.evolve_at == 2500

    def test_no_change_writes_nothing(self):
        writes = []
        apply(devolve, load=lambda: {}, save=writes.append)
        assert writes == []

    def test_concurrent_counts_are_not_lost(self):
        """The transcribe thread counts while the main thread handles a menu
        click; the lock keeps the read-modify-write whole."""
        threads = [threading.Thread(target=lambda: [apply(count_dictation) for _ in range(25)])
                   for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert mascots.current().count == 100


class TestMenu:
    def test_pikachu_progress_line_matches_the_brief(self):
        m = menu_state(Progress(count=312))
        assert m.progress == "Pikachu: 312 / 1,000 dictations to evolve"
        assert m.evolve_enabled and not m.devolve_enabled

    def test_raichu_enables_devolve_and_greys_out_evolve(self):
        m = menu_state(Progress(count=1234, stage=RAICHU))
        assert m.progress == "Raichu: evolved (1,234 dictations)"
        assert m.devolve_enabled and not m.evolve_enabled

    def test_after_devolve_the_progress_restarts_at_zero(self):
        p, _ = devolve(Progress(count=1234, stage=RAICHU))
        assert menu_state(p).progress == "Pikachu: 0 / 1,000 dictations to evolve"
        p, _ = count_dictation(p)
        assert menu_state(p).progress == "Pikachu: 1 / 1,000 dictations to evolve"

    def test_thunder_stone_early_then_devolve_restarts_at_zero(self):
        p, _ = evolve_now(Progress(count=40))
        p, _ = devolve(p)
        assert menu_state(p).progress == "Pikachu: 0 / 1,000 dictations to evolve"

    def test_labels(self):
        assert mascots.EVOLVE_LABEL == "Evolve to Raichu (Thunder Stone)"
        assert mascots.DEVOLVE_LABEL == "Devolve to Pikachu"

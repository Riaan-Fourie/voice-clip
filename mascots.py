"""Which mascot a recording starts as (Jarvis #1169).

Every recording starts as Pikachu, and Pikachu evolves into Raichu after 10
seconds of that recording (the overlay does that: overlay.EVOLVE_AFTER_SECONDS).
The menu has two clicks, each acting at once with no confirmation:

    Evolve to Raichu (Thunder Stone)   every recording starts as Raichu
    Devolve to Pikachu                 back to the default: Pikachu, evolving at 10 s

The choice is kept in ~/.voice-clip/settings.json as `mascot_stage`
("pikachu" or "raichu"), beside the mic and transition choices.

The first version of #1169 evolved Pikachu after 1,000 dictations and kept
`dictation_count` and `evolve_at`. Those keys are no longer read; a save here
removes them if an earlier build left them behind.

Pure logic plus one locked read-modify-write; no AppKit, so it is tested
headless. The animation lives in overlay.py, the menu in main.py.
"""

import threading
from dataclasses import dataclass

from utils import load_settings, save_settings

PIKACHU = "pikachu"
RAICHU = "raichu"
STAGES = (PIKACHU, RAICHU)

STAGE_KEY = "mascot_stage"
RETIRED_KEYS = ("dictation_count", "evolve_at")   # the 1,000-dictation trigger

EVOLVE_LABEL = "Evolve to Raichu (Thunder Stone)"
DEVOLVE_LABEL = "Devolve to Pikachu"


def stage_from_settings(settings: dict) -> str:
    """The saved start mascot; anything unknown is the default, Pikachu."""
    stage = settings.get(STAGE_KEY, PIKACHU)
    return stage if stage in STAGES else PIKACHU


def into_settings(stage: str, settings: dict) -> dict:
    """Write the start mascot, drop the retired keys, leave the rest alone."""
    settings[STAGE_KEY] = stage
    for key in RETIRED_KEYS:
        settings.pop(key, None)
    return settings


# --- the two clicks ---------------------------------------------------------
# Each returns (new stage, whether it changed).

def evolve_now(stage: str):
    """The Thunder Stone: every recording starts as Raichu from now on."""
    if stage == RAICHU:
        return stage, False
    return RAICHU, True


def devolve(stage: str):
    """Back to the default: every recording starts as Pikachu and evolves at 10 s."""
    if stage == PIKACHU:
        return stage, False
    return PIKACHU, True


# --- the menu ---------------------------------------------------------------

@dataclass(frozen=True)
class MenuState:
    evolve_enabled: bool       # "Evolve to Raichu (Thunder Stone)"
    devolve_enabled: bool      # "Devolve to Pikachu"


def menu_state(stage: str) -> MenuState:
    return MenuState(evolve_enabled=stage != RAICHU, devolve_enabled=stage == RAICHU)


# --- persistence ------------------------------------------------------------

# Menu clicks and app start-up both read-modify-write settings.json; the lock
# keeps two clicks in quick succession from losing one.
_lock = threading.Lock()


def current(load=load_settings) -> str:
    return stage_from_settings(load())


def apply(change, load=load_settings, save=save_settings):
    """Apply one click to the saved stage, saving only if it changed.

    Returns (stage after the click, whether it changed)."""
    with _lock:
        settings = load()
        before = stage_from_settings(settings)
        after, changed = change(before)
        if changed:
            save(into_settings(after, settings))
        return after, changed

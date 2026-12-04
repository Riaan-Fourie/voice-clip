"""Pikachu evolves into Raichu (Jarvis #1169).

Every dictation with words counts toward the evolution. At EVOLVE_EVERY
(1,000) dictations Pikachu evolves; a Thunder Stone in the menu evolves it at
once, and "Back to Pikachu" undoes it. Everything is kept in
~/.voice-clip/settings.json, beside the mic and transition choices:

    dictation_count   every dictation with words since this shipped (no backfill)
    mascot_stage      "pikachu" or "raichu"
    evolve_at         the count at which Pikachu next evolves

"Back to Pikachu" moves evolve_at to the current count plus 1,000, so the next
dictation does not evolve it straight back. The lifetime count is kept.

Pure logic plus one locked read-modify-write; no AppKit, so it is tested
headless. The overlay animation lives in overlay.py, the menu in main.py.
"""

import threading
from dataclasses import dataclass, replace

from utils import load_settings, save_settings

PIKACHU = "pikachu"
RAICHU = "raichu"
STAGES = (PIKACHU, RAICHU)
NAMES = {PIKACHU: "Pikachu", RAICHU: "Raichu"}

EVOLVE_EVERY = 1000

COUNT_KEY = "dictation_count"
STAGE_KEY = "mascot_stage"
EVOLVE_AT_KEY = "evolve_at"

THUNDER_STONE_LABEL = "Use a Thunder Stone (evolve now)"
BACK_LABEL = "Back to Pikachu"


@dataclass(frozen=True)
class Progress:
    count: int = 0
    stage: str = PIKACHU
    evolve_at: int = EVOLVE_EVERY

    @property
    def evolved(self) -> bool:
        return self.stage == RAICHU

    @property
    def toward(self) -> int:
        """Dictations counted toward the next evolution, 0 to EVOLVE_EVERY."""
        start = self.evolve_at - EVOLVE_EVERY
        return max(0, min(EVOLVE_EVERY, self.count - start))


def _whole(value, default, minimum):
    """A JSON number as an int >= minimum, or the default. bool is not a number."""
    if isinstance(value, bool):
        return default
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if not isinstance(value, int) or value < minimum:
        return default
    return value


def from_settings(settings: dict) -> Progress:
    """Read the progress; a missing or corrupt value falls back to its default."""
    stage = settings.get(STAGE_KEY, PIKACHU)
    return Progress(
        count=_whole(settings.get(COUNT_KEY), 0, 0),
        stage=stage if stage in STAGES else PIKACHU,
        evolve_at=_whole(settings.get(EVOLVE_AT_KEY), EVOLVE_EVERY, 1),
    )


def into_settings(progress: Progress, settings: dict) -> dict:
    """Write the progress into a settings dict, leaving every other key alone."""
    settings[COUNT_KEY] = progress.count
    settings[STAGE_KEY] = progress.stage
    settings[EVOLVE_AT_KEY] = progress.evolve_at
    return settings


# --- the three changes ------------------------------------------------------
# Each returns (new progress, whether Pikachu/Raichu changed form).

def count_dictation(p: Progress):
    """One more dictation. Evolves Pikachu when the count reaches evolve_at."""
    p = replace(p, count=p.count + 1)
    if p.stage == PIKACHU and p.count >= p.evolve_at:
        return replace(p, stage=RAICHU), True
    return p, False


def use_thunder_stone(p: Progress):
    """Evolve now, whatever the count. Raichu already: nothing happens."""
    if p.evolved:
        return p, False
    return replace(p, stage=RAICHU), True


def back_to_pikachu(p: Progress):
    """Undo the evolution. The next one is another EVOLVE_EVERY dictations away."""
    if not p.evolved:
        return p, False
    return replace(p, stage=PIKACHU, evolve_at=p.count + EVOLVE_EVERY), True


# --- the menu ---------------------------------------------------------------

@dataclass(frozen=True)
class MenuState:
    progress: str              # the greyed-out first line
    thunder_stone_shown: bool  # "Use a Thunder Stone (evolve now)"
    back_shown: bool           # "Back to Pikachu"


def progress_label(p: Progress) -> str:
    if p.evolved:
        return f"{NAMES[RAICHU]}: evolved ({p.count:,} dictations)"
    return f"{NAMES[PIKACHU]}: {p.toward:,} / {EVOLVE_EVERY:,} dictations to evolve"


def menu_state(p: Progress) -> MenuState:
    return MenuState(
        progress=progress_label(p),
        thunder_stone_shown=not p.evolved,
        back_shown=p.evolved,
    )


# --- persistence ------------------------------------------------------------

# The transcribe thread counts while the main thread handles menu clicks; both
# read-modify-write settings.json, so a lock keeps one from losing the other.
_lock = threading.Lock()


def current(load=load_settings) -> Progress:
    return from_settings(load())


def apply(change, load=load_settings, save=save_settings):
    """Apply one change to the saved progress and save it if anything moved.

    Returns (progress after the change, whether the form changed)."""
    with _lock:
        settings = load()
        before = from_settings(settings)
        after, changed = change(before)
        if after != before:
            save(into_settings(after, settings))
        return after, changed

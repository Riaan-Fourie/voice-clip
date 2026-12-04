"""The evolution on screen (Jarvis #1169): the overlay's state machine, the
animation timeline, both mascots' assets, and the real drawing code rendered
offscreen. No window is ever put on screen here: window creation, presenting
and AppKit timers are stubbed, and drawing goes into an in-memory bitmap."""

import json
import math
import os

import numpy as np
import pytest
import Quartz
from AppKit import NSGraphicsContext, NSPoint, NSRect, NSSize

import overlay


# --- helpers ----------------------------------------------------------------

class FakeView:
    """Stands in for MascotView: records what the overlay asks of it."""

    def __init__(self):
        self.calls = []
        self._evo_t = 0.0

    def use_mascot(self, name):
        self.calls.append(("use_mascot", name))

    def begin_evolution(self, a, b, seconds=overlay.EVOLUTION_SECONDS):
        self.calls.append(("begin_evolution", a, b))

    def end_evolution(self):
        self.calls.append(("end_evolution",))


class FakeWindow:
    def __init__(self):
        self.calls = []

    def setAlphaValue_(self, a):
        self.calls.append(("alpha", a))

    def orderOut_(self, _):
        self.calls.append(("orderOut",))


class FakeTimer:
    def invalidate(self):
        pass


@pytest.fixture
def later(monkeypatch):
    """Capture AppHelper.callLater instead of scheduling on a run loop."""
    from PyObjCTools import AppHelper
    scheduled = []
    monkeypatch.setattr(AppHelper, "callLater",
                        lambda delay, fn, *a, **k: scheduled.append((delay, fn, a)))
    return scheduled


@pytest.fixture
def ov(later):
    """A RecordingOverlay whose window, view and presenting are all fakes."""
    o = overlay.RecordingOverlay(mascot="pikachu")
    o.presented = 0

    def ensure():
        if o._window is None:
            o._window = FakeWindow()
            o._view = FakeView()
            o._view.use_mascot(o._mascot_name)

    def present():
        o.presented += 1
        o._timer = FakeTimer()

    o._ensure_window = ensure
    o._present = present
    o._is_onscreen = lambda: True
    return o


def _end_timer(later):
    """The callLater that ends the evolution (the other is the on-screen probe)."""
    ends = [(d, fn, a) for (d, fn, a) in later if fn.__name__ == "_finish_evolution"]
    assert len(ends) == 1
    return ends[0]


# --- the state machine --------------------------------------------------------

class TestEvolutionStateMachine:
    def test_evolution_shows_then_hides_after_three_seconds(self, ov, later):
        ov.play_evolution("pikachu", "raichu")
        assert ov.evolving and not ov.visible
        assert ov.mascot == "raichu"
        assert ("begin_evolution", "pikachu", "raichu") in ov._view.calls
        assert ov.presented == 1
        delay, fn, args = _end_timer(later)
        assert delay == pytest.approx(3.0, abs=0.5)
        fn(*args)
        assert not ov.evolving
        assert ("orderOut",) in ov._window.calls
        assert ov.mascot == "raichu"

    def test_recording_mid_animation_cuts_to_the_recording_overlay(self, ov, later):
        ov.play_evolution("pikachu", "raichu")
        ov.show()
        assert ov.visible and not ov.evolving
        assert ("end_evolution",) in ov._view.calls
        assert ov._view.calls[-1] == ("use_mascot", "raichu")  # new mascot, recording mode
        # the evolution's own end timer fires later: it must not hide the recording
        delay, fn, args = _end_timer(later)
        fn(*args)
        assert ov.visible
        assert ("orderOut",) not in ov._window.calls

    def test_evolving_during_a_recording_just_switches_the_mascot(self, ov, later):
        ov.show()
        ov._view.calls.clear()
        ov.play_evolution("pikachu", "raichu")
        assert not ov.evolving and ov.visible
        assert ov._view.calls == [("use_mascot", "raichu")]
        assert not [c for c in later if c[1].__name__ == "_finish_evolution"]

    def test_hide_during_the_animation_ends_it(self, ov, later):
        ov.play_evolution("pikachu", "raichu")
        ov.hide()
        assert not ov.evolving
        assert ("orderOut",) in ov._window.calls

    def test_back_to_pikachu_mid_animation_ends_it_and_switches(self, ov, later):
        ov.play_evolution("pikachu", "raichu")
        ov.set_mascot("pikachu")
        assert not ov.evolving
        assert ov.mascot == "pikachu"
        assert ov._view.calls[-1] == ("use_mascot", "pikachu")

    def test_a_wedged_window_during_the_animation_is_rebuilt_and_carries_on(self, ov, later):
        ov.play_evolution("pikachu", "raichu")
        ov._view._evo_t = 0.4
        ov._is_onscreen = lambda: False

        def rebuild():
            ov._window = FakeWindow()
            ov._view = FakeView()
        ov._rebuild_window = rebuild
        ov._verify_onscreen()
        assert ("begin_evolution", "pikachu", "raichu") in ov._view.calls
        assert ov._view._evo_t == pytest.approx(0.4)
        assert ov.presented == 2


# --- the timeline -------------------------------------------------------------

class TestTimeline:
    S = overlay.EVOLUTION_SECONDS

    def test_starts_as_the_old_form_in_colour(self):
        f = overlay.evolution_frame(0.0)
        assert f.form == "from" and f.white == 0.0

    def test_turns_into_a_white_silhouette(self):
        f = overlay.evolution_frame(self.S * 0.2)
        assert f.white == 1.0 and f.glow > 0.5

    def test_silhouette_flickers_between_both_forms_faster_and_faster(self):
        ts = np.arange(self.S * overlay._EVO_WHITEN, self.S * overlay._EVO_FLICKER, 1 / 120)
        forms = [overlay.evolution_frame(t).form for t in ts]
        assert {"from", "to"} <= set(forms)
        swaps = [i for i in range(1, len(forms)) if forms[i] != forms[i - 1]]
        half = len(forms) // 2
        first, second = sum(i < half for i in swaps), sum(i >= half for i in swaps)
        assert len(swaps) >= 8
        assert second > first

    def test_burst_of_light_on_the_new_form(self):
        t = self.S * (overlay._EVO_FLICKER + overlay._EVO_BURST) / 2
        f = overlay.evolution_frame(t)
        assert f.form == "to" and 0 < f.burst < 1

    def test_ends_as_the_new_form_in_colour(self):
        f = overlay.evolution_frame(self.S)
        assert f.form == "to" and f.white == 0.0 and f.reveal == 1.0

    def test_new_form_from_the_burst_on(self):
        for t in np.linspace(self.S * overlay._EVO_FLICKER, self.S, 30):
            assert overlay.evolution_frame(t).form == "to"


# --- the assets -----------------------------------------------------------------

class TestAssets:
    @pytest.mark.parametrize("name", ["pikachu", "raichu"])
    def test_layout_is_one_folder_per_mascot(self, name):
        gif, anchors = overlay._mascot_paths(name)
        assert os.path.isfile(gif) and os.path.isfile(anchors)

    @pytest.mark.parametrize("name", ["pikachu", "raichu"])
    def test_every_frame_has_its_cheeks(self, name):
        overlay._MASCOT_CACHE.clear()
        m = overlay._load_mascot(name)
        assert m is not None and len(m.frames) >= 10
        assert len(m.anchors) == len(m.frames) == len(m.delays)
        for a in m.anchors:
            assert len(a) == 2
            for (x, y) in a:
                assert 0.0 < x < 1.0 and 0.0 < y < 1.0

    def test_raichu_throws_more_and_thicker_bolts(self):
        overlay._MASCOT_CACHE.clear()
        p = overlay._load_mascot("pikachu").effect
        r = overlay._load_mascot("raichu").effect
        assert r["bolts"] > p["bolts"] and r["width"] > p["width"]

    def test_pikachu_keeps_its_original_look(self):
        overlay._MASCOT_CACHE.clear()
        e = overlay._load_mascot("pikachu").effect
        assert e == {"bolts": 1.0, "width": 1.0, "length": 1.0, "glow": 1.0,
                     "arc_at": 0.75, "fan": "body"}

    def test_a_wild_effect_is_clamped_so_it_cannot_fill_the_screen(self):
        e = overlay._effect_from({"effect": {"bolts": 50, "length": 9, "width": "x"}})
        assert e["bolts"] <= 2.5 and e["length"] <= 1.5 and e["width"] == 1.0

    def test_missing_assets_fall_back_to_the_dot(self):
        assert overlay._load_mascot("no-such-mascot") is None
        v = overlay.MascotView.alloc().initWithFrame_(NSRect(NSPoint(0, 0), NSSize(300, 300)))
        v.use_mascot("no-such-mascot")
        img = _render(v)                     # draws the pulsing dot, no exception
        assert img[..., 3].max() > 0


# --- the real drawing code, offscreen -----------------------------------------------

W, H = 600, 520


def _render(view):
    """Draw a view into an in-memory RGBA bitmap; returns an HxWx4 array."""
    w, h = int(view.bounds().size.width), int(view.bounds().size.height)
    cs = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
    cg = Quartz.CGBitmapContextCreate(None, w, h, 8, w * 4, cs,
                                      Quartz.kCGImageAlphaPremultipliedLast)
    ctx = NSGraphicsContext.graphicsContextWithCGContext_flipped_(cg, False)
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.setCurrentContext_(ctx)
    try:
        view.drawRect_(view.bounds())
    finally:
        NSGraphicsContext.restoreGraphicsState()
    data = Quartz.CGDataProviderCopyData(
        Quartz.CGImageGetDataProvider(Quartz.CGBitmapContextCreateImage(cg)))
    return np.frombuffer(bytes(data), dtype=np.uint8).reshape(h, w, 4)


def _view(name, level=1.0, seconds=20.0):
    v = overlay.MascotView.alloc().initWithFrame_(NSRect(NSPoint(0, 0), NSSize(W, H)))
    v.use_mascot(name)
    v.setLevel_(level)
    for _ in range(int(seconds * 30)):
        v.step(1 / 30)
    return v


def _outside_mascot(img):
    """Lit pixels that are not the mascot itself: the lightning."""
    m = overlay.MASCOT_SIZE
    cx, cy = W / 2, overlay.MASCOT_BOTTOM_MARGIN + m / 2
    lit = img[..., 3] > 40
    ys, xs = np.nonzero(lit)
    # bitmap rows run top-down; the view's y runs bottom-up
    vy = H - 1 - ys
    inside = (np.abs(xs - cx) < m / 2) & (np.abs(vy - cy) < m / 2)
    return xs[~inside], vy[~inside], cx, cy


class TestDrawing:
    @pytest.mark.parametrize("name", ["pikachu", "raichu"])
    def test_recording_draws_the_mascot_and_lightning(self, name):
        img = _render(_view(name, level=0.8, seconds=5))
        xs, _, _, _ = _outside_mascot(img)
        assert len(xs) > 500, "lightning around the mascot"

    def test_raichu_halo_is_stronger_than_pikachus(self):
        """More and thicker bolts, not a longer reach: same loudness, same moment."""
        def measure(name):
            xs, ys, cx, cy = _outside_mascot(_render(_view(name)))
            return len(xs), np.hypot(xs - cx, ys - cy).max()
        p_lit, p_reach = measure("pikachu")
        r_lit, r_reach = measure("raichu")
        assert r_lit > 1.5 * p_lit, (p_lit, r_lit)
        assert r_reach < 1.2 * p_reach, (p_reach, r_reach)

    @pytest.mark.parametrize("name", ["pikachu", "raichu"])
    def test_loudest_longest_storm_stays_around_the_body(self, name):
        """#276: a halo around the body, never the screen. At full volume after
        20 s of talking, no lit pixel is more than 2 mascot sizes out."""
        xs, ys, cx, cy = _outside_mascot(_render(_view(name, level=1.0, seconds=20)))
        far = np.hypot(xs - cx, ys - cy).max()
        assert far < 2.0 * overlay.MASCOT_SIZE, far

    def test_every_moment_of_the_evolution_draws_and_stays_bounded(self):
        v = overlay.MascotView.alloc().initWithFrame_(NSRect(NSPoint(0, 0), NSSize(W, H)))
        v.use_mascot("pikachu")
        v.begin_evolution("pikachu", "raichu")
        assert v.evolving()
        lit_frames = 0
        for i in range(int(overlay.EVOLUTION_SECONDS * 30)):
            if i % 6 == 0:
                img = _render(v)
                xs, ys, cx, cy = _outside_mascot(img)
                if img[..., 3].max() > 0:
                    lit_frames += 1
                if len(xs):
                    assert np.hypot(xs - cx, ys - cy).max() < 2.0 * overlay.MASCOT_SIZE
            v.step(1 / 30)
        assert lit_frames >= 14
        v.end_evolution()
        assert not v.evolving()

"""Floating recording overlay — an animated mascot whose cheeks throw
voice-reactive lightning while recording, and which can evolve (#1169).

The mascot GIF loops on its own; the lightning is drawn live in Cocoa
(NSBezierPath) and scales with the mic level the recorder streams in — a lazy
spark or two when quiet, a full crackling storm when loud. Each mascot is one
folder (#274):

    assets/<name>/mascot.gif     the looping animation
    assets/<name>/anchors.json   per-frame delays + cheek anchors, and the
                                 lightning style (Raichu's is stronger)

The anchors are baked offline by scripts/bake_mascot.py, so the app needs no
image analysis at runtime. Falls back to a simple pulsing dot if a mascot's
assets are missing, so a bad asset never leaves recording with no visible
indicator.

play_evolution() shows the overlay for EVOLUTION_SECONDS while not recording:
a white glowing silhouette flickers between the two forms, a burst of light,
then the new form. A recording that starts meanwhile cuts straight to the
normal recording overlay with the new mascot.
"""

import json
import math
import os
import random
import threading
from collections import namedtuple

from utils import _log as _log_base


def _log(msg):
    _log_base(msg, tag="overlay")


import objc
from AppKit import (
    NSPanel,
    NSView,
    NSColor,
    NSBezierPath,
    NSGradient,
    NSGraphicsContext,
    NSImage,
    NSCompositingOperationSourceAtop,
    NSCompositingOperationSourceOver,
    NSRectFillUsingOperation,
    NSWindowStyleMaskBorderless,
    NSWindowStyleMaskNonactivatingPanel,
    NSWindowStyleMaskUtilityWindow,
    NSBackingStoreBuffered,
    NSScreen,
    NSRect,
    NSPoint,
    NSSize,
)
from Foundation import NSTimer, NSURL
import Quartz

ABOVE_ALL_LEVEL = Quartz.kCGScreenSaverWindowLevel + 100

# Overlay geometry. The window now covers the WHOLE screen (transparent,
# click-through) so the cheek lightning can grow to fill it the longer you speak.
# The mascot itself stays this size, pinned near the bottom-centre.
MASCOT_SIZE = 118
MASCOT_BOTTOM_MARGIN = 110   # mascot centre this far up from the screen bottom

# Duration ramp: the bolts' reach grows from "just around the body" to "across the
# whole screen" over this many seconds of a single continuous recording. The longer
# you talk, the more the storm consumes the screen.
FILL_SECONDS = 16.0

# How long after show() to ask the WindowServer whether the panel really made it
# on screen. Long enough that compositing has settled (a check inline after
# orderFrontRegardless always reads False), short enough that a rescue still
# lands inside a normal press-and-hold recording (#323).
_ONSCREEN_CHECK_DELAY = 0.35

_ASSET_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
DEFAULT_MASCOT = "pikachu"

# How long the evolution plays before the overlay hides again (#1169).
EVOLUTION_SECONDS = 3.0

Mascot = namedtuple("Mascot", "name frames delays anchors frame_size effect")

# Lightning style, as multipliers on Pikachu's original look (#273). The limits
# keep a bad anchors.json from throwing bolts across the screen: the storm is a
# halo around the body, never a screen-filler (#276).
_EFFECT_DEFAULTS = {"bolts": 1.0, "width": 1.0, "length": 1.0, "glow": 1.0, "arc_at": 0.75}
# Which way each cheek's fan of bolts points. "body": away from the middle of
# the mascot's square, Pikachu's original look (#273). "sideways": out to the
# left and right of the face, for a mascot whose cheeks sit high in the frame,
# where "away from the middle" would send every bolt up (Raichu).
_FANS = ("body", "sideways")
_EFFECT_LIMITS = {"bolts": (0.5, 2.5), "width": (0.5, 2.5), "length": (0.5, 1.5),
                  "glow": (0.5, 2.0), "arc_at": (0.3, 1.0)}


def _mascot_paths(name):
    folder = os.path.join(_ASSET_DIR, os.path.basename(str(name)))
    return os.path.join(folder, "mascot.gif"), os.path.join(folder, "anchors.json")


def _effect_from(meta):
    raw = meta.get("effect") or {}
    out = {}
    for key, default in _EFFECT_DEFAULTS.items():
        try:
            v = float(raw.get(key, default))
        except (TypeError, ValueError):
            v = default
        lo, hi = _EFFECT_LIMITS[key]
        out[key] = min(hi, max(lo, v))
    out["fan"] = raw.get("fan") if raw.get("fan") in _FANS else "body"
    return out


_MASCOT_CACHE = {}


def _load_mascot(name=DEFAULT_MASCOT):
    """Load a mascot's GIF frames (as NSImage) + baked per-frame delays and cheek
    anchors, and its lightning style. Returns a Mascot, or None on any failure.

    Cached process-wide per mascot: the window (and with it the view) is rebuilt
    when it wedges (#323), and a rebuild must not cost a GIF decode off disk
    mid-recording. _forget_mascots() drops the ones no longer on screen."""
    cached = _MASCOT_CACHE.get(name)
    if cached is not None:
        return cached
    gif_path, anchors_path = _mascot_paths(name)
    try:
        with open(anchors_path) as f:
            meta = json.load(f)
        fw, fh = meta["frame_size"]
        url = NSURL.fileURLWithPath_(gif_path)
        src = Quartz.CGImageSourceCreateWithURL(url, None)
        if src is None:
            _log(f"mascot: could not open {gif_path}")
            return None
        count = Quartz.CGImageSourceGetCount(src)
        frames, delays, anchors = [], [], []
        mframes = meta["frames"]
        for i in range(min(count, len(mframes))):
            cg = Quartz.CGImageSourceCreateImageAtIndex(src, i, None)
            img = NSImage.alloc().initWithCGImage_size_(cg, NSSize(fw, fh))
            frames.append(img)
            delays.append(max(0.02, float(mframes[i].get("delay", 0.06))))
            anchors.append([tuple(c) for c in mframes[i].get("anchors", [])])
        if not frames:
            return None
        _log(f"mascot: loaded {len(frames)} frames from {gif_path}")
        m = Mascot(name, frames, delays, anchors, (fw, fh), _effect_from(meta))
        _MASCOT_CACHE[name] = m
        return m
    except Exception as e:
        _log(f"mascot: load failed for {name}: {e}")
        return None


def _forget_mascots(keep):
    """Drop cached mascots not in `keep`, so an evolved-away Pikachu does not
    hold its decoded frames for the rest of the process."""
    for name in list(_MASCOT_CACHE):
        if name not in keep:
            del _MASCOT_CACHE[name]


class _Player:
    """A frame cursor through one mascot's loop (plain Python, no AppKit)."""

    def __init__(self, mascot):
        self.mascot = mascot
        self.idx = 0
        self.accum = 0.0

    def step(self, dt):
        if self.mascot is None:
            return
        delays = self.mascot.delays
        self.accum += dt
        # advance as many frames as elapsed (handles slow ticks)
        guard = 0
        while self.accum >= delays[self.idx] and guard < len(delays):
            self.accum -= delays[self.idx]
            self.idx = (self.idx + 1) % len(delays)
            guard += 1

    def frame(self):
        return self.mascot.frames[self.idx % len(self.mascot.frames)]

    def anchors(self):
        return self.mascot.anchors[self.idx % len(self.mascot.anchors)]


# --- the evolution timeline (#1169) ----------------------------------------
# Fractions of EVOLUTION_SECONDS. Like the games: the old form turns into a
# white silhouette, the silhouette swaps between the two forms faster and
# faster, a burst of light, and the new form's colour comes back.
_EVO_WHITEN = 0.12        # old form fades to a white silhouette
_EVO_FLICKER = 0.58       # silhouettes swap, faster and faster
_EVO_BURST = 0.70         # burst of light on the new silhouette
#                           then the new form's colour returns, to 1.0
_EVO_SWAP_SLOWEST = 0.30  # seconds per swap at the start of the flicker
_EVO_SWAP_FASTEST = 0.045  # ... and at its end

EvoFrame = namedtuple("EvoFrame", "form white glow burst reveal")


def _smooth(x):
    x = max(0.0, min(1.0, x))
    return x * x * (3.0 - 2.0 * x)


def evolution_frame(t, seconds=EVOLUTION_SECONDS):
    """What the evolution looks like t seconds in.

    form    "from" or "to": which mascot's shape to draw
    white   0..1, how far that shape is washed to a white silhouette
    glow    0..1, the glow around it
    burst   0..1 through the burst of light, else 0
    reveal  0..1 as the new form's colour returns, else 0"""
    u = max(0.0, t / seconds)
    if u < _EVO_WHITEN:
        w = _smooth(u / _EVO_WHITEN)
        return EvoFrame("from", w, w, 0.0, 0.0)
    if u < _EVO_FLICKER:
        span = (_EVO_FLICKER - _EVO_WHITEN) * seconds
        x = (u - _EVO_WHITEN) / (_EVO_FLICKER - _EVO_WHITEN)
        k = math.log(_EVO_SWAP_FASTEST / _EVO_SWAP_SLOWEST)
        # swaps so far: the integral of 1/period, period shrinking exponentially
        swaps = span / _EVO_SWAP_SLOWEST * (1.0 - math.exp(-k * x)) / k
        form = "from" if int(swaps) % 2 == 0 else "to"
        return EvoFrame(form, 1.0, 0.75 + 0.25 * x, 0.0, 0.0)
    if u < _EVO_BURST:
        b = (u - _EVO_FLICKER) / (_EVO_BURST - _EVO_FLICKER)
        return EvoFrame("to", 1.0, 1.0, b, 0.0)
    r = min(1.0, (u - _EVO_BURST) / (1.0 - _EVO_BURST))
    return EvoFrame("to", 1.0 - _smooth(r * 1.6), 1.0 - _smooth(r * 1.3), 0.0, r)


def _jagged(x0, y0, x1, y1, jitter, rng):
    """Midpoint-displacement jagged polyline from (x0,y0)->(x1,y1)."""
    pts = [(x0, y0), (x1, y1)]
    for _ in range(4):
        out = []
        for i in range(len(pts) - 1):
            ax, ay = pts[i]
            bx, by = pts[i + 1]
            mx, my = (ax + bx) / 2.0, (ay + by) / 2.0
            nx, ny = -(by - ay), (bx - ax)
            ln = math.hypot(nx, ny) or 1.0
            off = (rng.random() - 0.5) * jitter
            out.append((ax, ay))
            out.append((mx + nx / ln * off, my + ny / ln * off))
        out.append(pts[-1])
        pts = out
        jitter *= 0.55
    return pts


def _polyline_path(pts):
    path = NSBezierPath.bezierPath()
    path.moveToPoint_(NSPoint(pts[0][0], pts[0][1]))
    for (x, y) in pts[1:]:
        path.lineToPoint_(NSPoint(x, y))
    return path


class MascotView(NSView):
    """Draws the looping mascot frame + cheek lightning scaled to mic level,
    or, in evolution mode, the evolution animation (#1169)."""

    def initWithFrame_(self, frame):
        self = objc.super(MascotView, self).initWithFrame_(frame)
        if self is None:
            return None
        self._level = 0.0          # target level from the recorder
        self._smooth = 0.0         # smoothed level actually rendered
        self._elapsed = 0.0        # seconds since this recording started (drives fill)
        self._player = _Player(None)   # no mascot until use_mascot()
        self._mascot = None
        self._evo = None           # (from _Player, to _Player) while evolving
        self._evo_t = 0.0          # seconds into the evolution
        self._evo_seconds = EVOLUTION_SECONDS
        self._tick = 0
        self._rng = random.Random(1234)
        return self

    # --- state in --------------------------------------------------------
    def setLevel_(self, level):
        self._level = float(level)

    @objc.python_method
    def use_mascot(self, name):
        """Show this mascot from its first frame (fallback dot if it won't load)."""
        self._mascot = _load_mascot(name)
        self._player = _Player(self._mascot)

    @objc.python_method
    def begin_evolution(self, from_name, to_name, seconds=EVOLUTION_SECONDS):
        """Switch to the evolution animation. Needs both mascots; without either
        there is nothing to animate, so it just shows the new one."""
        old, new = _load_mascot(from_name), _load_mascot(to_name)
        self.use_mascot(to_name)
        self._evo_t = 0.0
        self._evo_seconds = seconds
        self._evo = (_Player(old), _Player(new)) if (old and new) else None

    @objc.python_method
    def end_evolution(self):
        self._evo = None
        self._evo_t = 0.0

    @objc.python_method
    def evolving(self):
        return self._evo is not None

    @objc.python_method
    def reset_recording(self):
        self._level = 0.0
        self._smooth = 0.0
        self._elapsed = 0.0       # restart the fill ramp each recording

    def advance_(self, timer):
        """NSTimer callback (v@:@) — advance the mascot frame + repaint."""
        self.step(1.0 / 30.0)
        self.setNeedsDisplay_(True)

    @objc.python_method
    def step(self, interval):
        # ease the rendered level toward the target so bolts swell/settle
        self._smooth += (self._level - self._smooth) * 0.35
        self._elapsed += interval
        self._tick += 1
        if self._evo is not None:
            self._evo_t += interval
            for p in self._evo:
                p.step(interval)
        else:
            self._player.step(interval)

    # --- drawing ---------------------------------------------------------
    def drawRect_(self, rect):
        NSColor.clearColor().set()
        NSBezierPath.fillRect_(self.bounds())

        b = self.bounds()
        m = MASCOT_SIZE
        # mascot pinned near bottom-centre of the (full-screen) view
        cx = b.size.width / 2.0
        cy = MASCOT_BOTTOM_MARGIN + m / 2.0
        mrect = NSRect(NSPoint(cx - m / 2.0, cy - m / 2.0), NSSize(m, m))

        if self._evo is not None:
            self._draw_evolution(mrect, cx, cy, m)
            return

        if self._mascot is None:
            self._draw_fallback(cx, cy, m)
            return

        # reach: 0 → a tight spark halo, 1 → a slightly bigger halo around the
        # body (still bounded to the mascot, never the whole screen — #276).
        reach = max(0.0, min(1.0, self._elapsed / FILL_SECONDS))
        level = max(0.0, min(1.0, self._smooth))
        # Draw lightning BEHIND the mascot so bolts read as coming from
        # behind/around it, then the mascot on top.
        self._draw_lightning(self._anchor_points(self._player, mrect), cx, cy, m,
                             reach, level, self._mascot.effect)
        frame = self._player.frame()
        frame.drawInRect_fromRect_operation_fraction_(
            mrect, NSRect(NSPoint(0, 0), frame.size()),
            NSCompositingOperationSourceOver, 1.0,
        )

    @objc.python_method
    def _anchor_points(self, player, mrect):
        """Cheek anchors in view coords (non-flipped view: y grows up, GIF ny
        grows down, so flip)."""
        m = mrect.size.width
        return [(mrect.origin.x + nx * m, mrect.origin.y + (1.0 - ny) * m)
                for (nx, ny) in player.anchors()]

    @objc.python_method
    def _draw_lightning(self, anchors, cx, cy, span, reach, level, effect):
        # intensity: a always-on idle shimmer + the smoothed mic level
        intensity = 0.10 + 0.90 * level
        bolts, width, length = effect["bolts"], effect["width"], effect["length"]
        glow_k = effect["glow"]
        rng = self._rng
        # reseed slowly so bolts crackle but don't hard-strobe every frame
        rng.seed(self._tick // 2 * 977 + 31)

        glow = NSColor.colorWithCalibratedRed_green_blue_alpha_(
            1.0, 0.82, 0.16, min(0.85, 0.45 * glow_k))
        midc = NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.92, 0.36, 0.95)
        core = NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 1.0, 1.0, 1.0)
        # a stronger mascot (glow > 1) also gets a wide, faint outer glow
        aura = NSColor.colorWithCalibratedRed_green_blue_alpha_(
            1.0, 0.75, 0.10, 0.16 * (glow_k - 1.0) / 0.5) if glow_k > 1.0 else None

        # Bolts stay a small HALO around the body — never screen-filling (#276).
        # Reach is bounded to a fraction of the mascot size (not the screen
        # diagonal), so the storm crackles around the mascot without covering
        # the text the user is dictating over.
        reach_len = reach * span * 0.55 * (0.35 + 0.65 * level) * length
        # keep the fan modest so bolts don't wrap around and cover the screen
        spread_range = math.radians(150 + reach * 40)

        def stroke(p, w_glow, w_mid):
            if aura is not None:
                aura.set(); p.setLineWidth_(w_glow * 2.0); p.stroke()
            glow.set(); p.setLineWidth_(w_glow); p.stroke()
            midc.set(); p.setLineWidth_(w_mid); p.stroke()
            core.set(); p.setLineWidth_(1.5 * width); p.stroke()

        mid_x = sum(a[0] for a in anchors) / len(anchors) if len(anchors) > 1 else cx
        for (ax, ay) in anchors:
            if effect.get("fan") == "sideways":
                # out from the face, tilted a little up so the fans frame the head
                tilt = math.radians(12)
                base_ang = math.pi - tilt if ax < mid_x else tilt
            else:
                ox, oy = ax - cx, ay - cy
                base_ang = math.atan2(oy, ox) if (ox or oy) else math.pi / 2.0
            # a few more bolts, not a storm
            n = max(1, int((1 + intensity * 5 + reach * 3) * bolts))
            for i in range(n):
                spread = (i / max(1, n - 1) - 0.5) * spread_range
                a = base_ang + spread + (rng.random() - 0.5) * 0.4
                blen = (span * (0.14 + intensity * (0.24 + rng.random() * 0.26))
                        + reach_len * (0.45 + 0.55 * rng.random())) * length
                x1 = ax + math.cos(a) * blen
                y1 = ay + math.sin(a) * blen
                pts = _jagged(ax, ay, x1, y1, blen * 0.14 + 3, rng)
                p = _polyline_path(pts)
                p.setLineJoinStyle_(1)   # round
                p.setLineCapStyle_(1)
                stroke(p, (7 + intensity * 4 + reach * 4) * width,
                       (3 + intensity * 2 + reach * 2) * width)

            # bright glint sitting on the cheek (the spark source)
            r = span * 0.05 * (0.7 + intensity * 0.6) * (1.0 + 0.4 * (glow_k - 1.0))
            glow.set()
            NSBezierPath.bezierPathWithOvalInRect_(
                NSRect(NSPoint(ax - r, ay - r), NSSize(2 * r, 2 * r))).fill()
            core.set()
            rc = r * 0.45
            NSBezierPath.bezierPathWithOvalInRect_(
                NSRect(NSPoint(ax - rc, ay - rc), NSSize(2 * rc, 2 * rc))).fill()

        # on loud peaks, an arc leaps between the two cheeks
        if intensity > effect["arc_at"] and len(anchors) == 2:
            (a0x, a0y), (a1x, a1y) = anchors
            mx, my = (a0x + a1x) / 2.0, (a0y + a1y) / 2.0 + span * 0.10
            pts = _jagged(a0x, a0y, mx, my, span * 0.10, rng) + \
                _jagged(mx, my, a1x, a1y, span * 0.10, rng)
            p = _polyline_path(pts)
            p.setLineJoinStyle_(1); p.setLineCapStyle_(1)
            stroke(p, 8 * width, 4 * width)

    # --- the evolution (#1169) -------------------------------------------
    @objc.python_method
    def _draw_evolution(self, mrect, cx, cy, m):
        st = evolution_frame(self._evo_t, self._evo_seconds)
        old, new = self._evo
        player = old if st.form == "from" else new

        # fade in over the first moment and out over the last, so the overlay
        # neither pops on nor vanishes mid-glow when the window is ordered out
        u = self._evo_t / self._evo_seconds
        fade = min(_smooth(u / 0.05), 1.0 - _smooth((u - 0.92) / 0.08))
        Quartz.CGContextSetAlpha(NSGraphicsContext.currentContext().CGContext(),
                                 max(0.0, fade))

        # a soft light behind the form, bounded to the body (#276)
        if st.glow > 0:
            self._radial(cx, cy, m * (0.55 + 0.25 * st.glow),
                         (1.0, 0.97, 0.80, 0.55 * st.glow))

        # burst: rays and a widening ring of light behind the new form
        if st.burst > 0:
            self._draw_burst(cx, cy, m, st.burst)

        # the new form's stronger lightning cracks out as its colour returns
        if st.reveal > 0:
            self._draw_lightning(self._anchor_points(player, mrect), cx, cy, m,
                                 0.3, 0.1 + 0.6 * (1.0 - st.reveal), player.mascot.effect)

        self._draw_form(player.frame(), mrect, st.white, st.glow)

        # the flash itself sits on top, at its brightest early in the burst
        if st.burst > 0:
            flash = math.sin(math.pi * min(1.0, st.burst * 1.6)) * 0.95
            self._radial(cx, cy, m * (0.5 + 0.7 * st.burst), (1.0, 1.0, 1.0, flash))
        if st.reveal > 0:
            self._draw_sparkles(cx, cy, m, st.reveal)

    @objc.python_method
    def _draw_form(self, img, rect, white, glow):
        """The frame washed toward a white silhouette, with a glow that follows
        its outline. The wash is confined to the frame's own pixels by doing it
        inside a transparency layer (SourceAtop paints only where it is opaque)."""
        ctx = NSGraphicsContext.currentContext().CGContext()
        Quartz.CGContextSaveGState(ctx)
        if glow > 0:
            Quartz.CGContextSetShadowWithColor(
                ctx, Quartz.CGSizeMake(0, 0), 4 + 16 * glow,
                Quartz.CGColorCreateGenericRGB(1.0, 0.95, 0.62, min(1.0, glow)))
        Quartz.CGContextBeginTransparencyLayer(ctx, None)
        img.drawInRect_fromRect_operation_fraction_(
            rect, NSRect(NSPoint(0, 0), img.size()),
            NSCompositingOperationSourceOver, 1.0)
        if white > 0:
            NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 1.0, 1.0, white).set()
            NSRectFillUsingOperation(rect, NSCompositingOperationSourceAtop)
        Quartz.CGContextEndTransparencyLayer(ctx)
        Quartz.CGContextRestoreGState(ctx)

    @objc.python_method
    def _radial(self, cx, cy, radius, rgba):
        r, g, b, a = rgba
        if a <= 0 or radius <= 0:
            return
        inner = NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, a)
        outer = NSColor.colorWithCalibratedRed_green_blue_alpha_(r, g, b, 0.0)
        grad = NSGradient.alloc().initWithStartingColor_endingColor_(inner, outer)
        grad.drawFromCenter_radius_toCenter_radius_options_(
            NSPoint(cx, cy), 0.0, NSPoint(cx, cy), radius, 0)

    @objc.python_method
    def _draw_burst(self, cx, cy, m, b):
        rng = random.Random(77)
        rays = 16
        # stays above the screen's bottom edge: the mascot sits 1.4 sizes up
        reach = m * (0.5 + 0.6 * _smooth(b))
        alpha = 0.9 * (1.0 - b)
        NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.96, 0.70, alpha).set()
        for i in range(rays):
            a = (i / rays) * 2 * math.pi + b * 0.6 + rng.random() * 0.15
            ln = reach * (0.75 + 0.5 * rng.random())
            half = 0.045 + 0.03 * rng.random()
            p = NSBezierPath.bezierPath()
            p.moveToPoint_(NSPoint(cx, cy))
            p.lineToPoint_(NSPoint(cx + math.cos(a - half) * ln, cy + math.sin(a - half) * ln))
            p.lineToPoint_(NSPoint(cx + math.cos(a + half) * ln, cy + math.sin(a + half) * ln))
            p.closePath()
            p.fill()
        # a thin ring riding out on the front of the burst
        rr = m * (0.4 + 0.8 * _smooth(b))
        ring = NSBezierPath.bezierPathWithOvalInRect_(
            NSRect(NSPoint(cx - rr, cy - rr), NSSize(2 * rr, 2 * rr)))
        NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 1.0, 1.0, 0.8 * (1.0 - b)).set()
        ring.setLineWidth_(3.0 + 5.0 * (1.0 - b))
        ring.stroke()

    @objc.python_method
    def _draw_sparkles(self, cx, cy, m, r):
        """Four-point twinkles drifting out as the new form's colour returns."""
        rng = random.Random(5)
        fade = 1.0 - r
        if fade <= 0:
            return
        for i in range(10):
            a = rng.random() * 2 * math.pi
            d = m * (0.45 + 0.35 * rng.random() + 0.25 * r)
            sx, sy = cx + math.cos(a) * d, cy + math.sin(a) * d
            size = m * (0.035 + 0.03 * rng.random()) * (0.6 + 0.8 * abs(math.sin(r * 6 + i)))
            NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.97, 0.75, 0.95 * fade).set()
            p = NSBezierPath.bezierPath()
            p.moveToPoint_(NSPoint(sx, sy + size))
            p.lineToPoint_(NSPoint(sx + size * 0.25, sy + size * 0.25))
            p.lineToPoint_(NSPoint(sx + size, sy))
            p.lineToPoint_(NSPoint(sx + size * 0.25, sy - size * 0.25))
            p.lineToPoint_(NSPoint(sx, sy - size))
            p.lineToPoint_(NSPoint(sx - size * 0.25, sy - size * 0.25))
            p.lineToPoint_(NSPoint(sx - size, sy))
            p.lineToPoint_(NSPoint(sx - size * 0.25, sy + size * 0.25))
            p.closePath()
            p.fill()

    @objc.python_method
    def _draw_fallback(self, cx, cy, span):
        """No mascot assets — a pulsing yellow dot so recording is never silent."""
        level = max(0.0, min(1.0, self._smooth))
        r = span * 0.16 * (0.7 + level * 0.8)
        NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.85, 0.2, 0.95).set()
        NSBezierPath.bezierPathWithOvalInRect_(
            NSRect(NSPoint(cx - r, cy - r), NSSize(2 * r, 2 * r))).fill()

    def isFlipped(self):
        return False


class RecordingOverlay:
    """Manages the floating mascot window.

    Two reasons to be on screen: a recording (show/hide, `_visible`) and an
    evolution (play_evolution, `_evolving`), which plays only while not
    recording and gives way the moment a recording starts."""

    def __init__(self, mascot=DEFAULT_MASCOT):
        self._window = None
        self._view = None
        self._timer = None
        self._visible = False
        self._rebuilt_this_show = False
        self._mascot_name = mascot
        self._evolving = False
        self._evo_token = 0          # bumped on every start/cut, so a stale end timer is a no-op
        self._evo_names = None       # (from, to) of the evolution on screen
        self._evo_seconds = EVOLUTION_SECONDS

    def _ensure_window(self):
        if self._window is not None:
            return
        screen = NSScreen.mainScreen()
        # Cover the WHOLE screen (transparent, click-through) so the lightning can
        # grow to fill it. The mascot is drawn near the bottom-centre by the view.
        frame = screen.frame()
        style = (NSWindowStyleMaskBorderless
                 | NSWindowStyleMaskNonactivatingPanel
                 | NSWindowStyleMaskUtilityWindow)
        self._window = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            frame, style, NSBackingStoreBuffered, False,
        )
        self._window.setOpaque_(False)
        self._window.setBackgroundColor_(NSColor.clearColor())
        self._window.setIgnoresMouseEvents_(True)   # click-through — never blocks the user
        self._window.setHidesOnDeactivate_(False)
        self._window.setFloatingPanel_(True)
        self._window.setCollectionBehavior_((1 << 0) | (1 << 8) | (1 << 4))
        # ORDER MATTERS: setFloatingPanel_(True) forces the level to
        # NSFloatingWindowLevel (3), silently discarding any earlier
        # setLevel_(). Level 3 still wins against ordinary windows (level 0),
        # which is why this hid for so long — but it is nowhere near high
        # enough to clear a native-fullscreen space, so the mascot never drew
        # over Comet. Always set the level LAST (#284).
        self._raise_level()

        self._view = MascotView.alloc().initWithFrame_(
            NSRect(NSPoint(0, 0), frame.size))
        self._view.use_mascot(self._mascot_name)
        self._window.setContentView_(self._view)

    def _raise_level(self):
        """Force the panel back above every other window.

        Re-asserted on every show() rather than only at creation: AppKit resets
        a panel's level as a side effect of other setters (setFloatingPanel_ is
        the one that bit us), so treating the level as write-once is how it
        silently decays back to 3 (#284)."""
        self._window.setLevel_(ABOVE_ALL_LEVEL)

    def _pin_to_active_screen(self):
        """Move the (full-screen) window onto whatever screen is active RIGHT NOW.

        The window is created once but macOS is multi-monitor: mainScreen() at
        creation time may not be where the user is looking on the next recording,
        and screen.frame() carries a per-display origin. Without this the whole
        overlay stays stranded on the screen it was born on and the mascot never
        appears on the display the user is actually using (#275)."""
        screen = NSScreen.mainScreen()
        if screen is None:
            return
        frame = screen.frame()
        self._window.setFrame_display_(frame, False)
        self._view.setFrameSize_(frame.size)

    def _is_onscreen(self):
        """WindowServer truth: is our panel actually composited on the ACTIVE Space?

        NSWindow.isVisible() is useless here — a wedged window keeps reporting
        visible, keeps accepting setAlphaValue_/orderFrontRegardless, and keeps
        its correct frame and level, while the WindowServer displays nothing.
        Only the on-screen window list knows the difference (#323)."""
        if self._window is None:
            return False
        try:
            wid = self._window.windowNumber()
            if wid <= 0:
                return False
            info = Quartz.CGWindowListCopyWindowInfo(
                Quartz.kCGWindowListOptionOnScreenOnly
                | Quartz.kCGWindowListExcludeDesktopElements,
                Quartz.kCGNullWindowID,
            ) or []
            return any(w.get("kCGWindowNumber") == wid for w in info)
        except Exception as e:
            # Never let a diagnostic take the overlay down — assume healthy.
            _log(f"onscreen check failed: {e}")
            return True

    def _rebuild_window(self):
        """Throw the panel away and build a fresh one.

        The panel is otherwise created exactly once per process. After enough
        uptime and Space churn macOS can leave it permanently unable to join any
        Space, and no amount of re-asserting screen (#275) or level (#284)
        rescues it — the window itself is the stale thing. Rebuilding is the only
        way out, and it is cheap: the mascot frames are cached module-wide."""
        old = self._window
        self._window = None
        self._view = None
        if old is not None:
            try:
                old.orderOut_(None)
                old.close()
            except Exception as e:
                _log(f"rebuild: closing old window failed: {e}")
        self._ensure_window()

    def _present(self):
        """Raise, pin, reveal, and start the animation timer on the current panel."""
        self._raise_level()
        self._pin_to_active_screen()
        self._window.setAlphaValue_(1.0)
        self._window.orderFrontRegardless()
        if self._timer is not None:
            self._timer.invalidate()
        # NB: the timer targets self._view, so it MUST be re-armed after a
        # rebuild — the old timer would tick a view that is no longer on screen.
        self._timer = NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            1.0 / 30.0, self._view,
            objc.selector(MascotView.advance_, signature=b"v@:@"),
            None, True,
        )

    def _verify_onscreen(self):
        """One-shot rescue, ~a third of a second after show().

        Runs late deliberately: the WindowServer needs a moment to composite, so
        checking inline right after orderFrontRegardless would false-positive."""
        if not (self._visible or self._evolving) or self._window is None:
            return                      # recording/evolution already ended — nothing to rescue
        if self._rebuilt_this_show:
            return                      # one rebuild per recording, never a loop
        if self._is_onscreen():
            return                      # healthy: no rebuild, no flicker
        self._rebuilt_this_show = True
        _log("WEDGED: overlay window never joined the active Space — rebuilding (#323)")
        evo_t = getattr(self._view, "_evo_t", 0.0)
        self._rebuild_window()
        if self._evolving and not self._visible:
            # carry on from where the evolution was, on the new view
            self._view.begin_evolution(*self._evo_names, seconds=self._evo_seconds)
            self._view._evo_t = evo_t
        else:
            self._view._level = 0.0
            self._view._smooth = 0.0
            self._view._elapsed = 0.0
        self._present()
        _log("rebuild %s" % ("succeeded — mascot is on screen"
                             if self._is_onscreen() else
                             "FAILED — still off screen after rebuild"))

    def show(self):
        if self._visible:
            return

        def _show_on_main():
            _log(f"_show_on_main (thread={threading.current_thread().name})")
            self._ensure_window()
            if self._evolving:
                # A recording beats the evolution: cut straight to the normal
                # recording overlay, already showing the new form (#1169).
                _log("evolution: cut short by a recording")
                self._cancel_evolution()
            self._view._level = 0.0
            self._view._smooth = 0.0
            self._view._elapsed = 0.0   # restart the fill ramp each recording
            self._present()
            self._visible = True
            self._rebuilt_this_show = False
            # A wedged window fails silently — every call below succeeds and the
            # log looks perfect while nothing renders. Verify against the
            # WindowServer instead of trusting AppKit (#323).
            from PyObjCTools import AppHelper
            AppHelper.callLater(_ONSCREEN_CHECK_DELAY, self._verify_onscreen)

        if threading.current_thread() is threading.main_thread():
            _show_on_main()
        else:
            from PyObjCTools import AppHelper
            AppHelper.callAfter(_show_on_main)

    def hide(self):
        def _hide_on_main():
            _log("_hide_on_main")
            if self._evolving:
                self._cancel_evolution()
            if self._timer:
                self._timer.invalidate()
                self._timer = None
            if self._window:
                self._window.setAlphaValue_(0.0)
                self._window.orderOut_(None)
            self._visible = False

        if threading.current_thread() is threading.main_thread():
            _hide_on_main()
        else:
            from PyObjCTools import AppHelper
            AppHelper.callAfter(_hide_on_main)

    def set_level(self, level: float):
        if self._view:
            self._view.setLevel_(level)

    @property
    def visible(self):
        return self._visible

    @property
    def evolving(self):
        return self._evolving

    @property
    def mascot(self):
        return self._mascot_name

    # --- mascots and evolution (#1169) ------------------------------------
    @staticmethod
    def _on_main(fn, *args):
        """All AppKit work happens on the main thread; hop there if needed."""
        if threading.current_thread() is threading.main_thread():
            fn(*args)
        else:
            from PyObjCTools import AppHelper
            AppHelper.callAfter(fn, *args)

    def set_mascot(self, name):
        """Switch to another mascot, with no animation (Devolve to Pikachu)."""
        def _set_on_main():
            if self._evolving:
                self._finish_evolution(self._evo_token)
            self._mascot_name = name
            if self._view is not None:
                self._view.use_mascot(name)
            _forget_mascots({name})
            _log(f"mascot: now {name}")
        self._on_main(_set_on_main)

    def play_evolution(self, from_name, to_name, seconds=EVOLUTION_SECONDS):
        """Show the overlay for `seconds`, play the evolution, then hide.

        Mid-recording there is no stage for it: the recording overlay just
        switches to the new form. The new form is the mascot from now on."""
        def _evolve_on_main():
            self._mascot_name = to_name
            if self._visible:
                _log(f"evolution: {from_name} -> {to_name} during a recording, no show")
                self._view.use_mascot(to_name)
                _forget_mascots({to_name})
                return
            _log(f"evolution: {from_name} -> {to_name}")
            self._ensure_window()
            self._evo_token += 1
            token = self._evo_token
            self._evolving = True
            self._evo_names = (from_name, to_name)
            self._evo_seconds = seconds
            self._rebuilt_this_show = False
            self._view.begin_evolution(from_name, to_name, seconds)
            self._present()
            from PyObjCTools import AppHelper
            AppHelper.callLater(_ONSCREEN_CHECK_DELAY, self._verify_onscreen)
            AppHelper.callLater(seconds, self._finish_evolution, token)
        self._on_main(_evolve_on_main)

    def _cancel_evolution(self):
        """Stop the evolution where it is; the new form stays. Main thread."""
        self._evolving = False
        self._evo_token += 1
        if self._view is not None:
            self._view.end_evolution()
            self._view.use_mascot(self._mascot_name)
        _forget_mascots({self._mascot_name})

    def _finish_evolution(self, token):
        """The evolution's end timer. Hides the overlay unless a recording took
        it over (that bumped the token, so this one is stale). Main thread."""
        if token != self._evo_token or not self._evolving:
            return
        self._cancel_evolution()
        if not self._visible:
            if self._timer:
                self._timer.invalidate()
                self._timer = None
            if self._window:
                self._window.setAlphaValue_(0.0)
                self._window.orderOut_(None)
        _log("evolution: done")

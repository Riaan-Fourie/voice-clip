#!/usr/bin/env python3
"""Render the mascot overlay offscreen with the app's real drawing code (#1169).

No window, no hotkey, no speech model: a MascotView (overlay.py) is drawn
straight into a bitmap, tick by tick, exactly as the live NSTimer drives it.
Writes, under demo/ by default:

    pikachu-evolves.gif   one dictation of about 14 s: Pikachu with its
                          lightning, the evolution 10 s in, then Raichu with
                          its stronger halo to the end (blank before and after:
                          the overlay is only on screen while recording)
    pikachu-evolves.mp4   the same, sharper and at the full 30 fps (needs ffmpeg)
    pikachu-recording.png Pikachu mid-recording, talking loudly
    raichu-recording.png  Raichu mid-recording, same level and moment

The voice level is a made-up, speech-like rhythm (syllables, words, short
pauses), and the "REC 0:07" timer is drawn by this script, not by the app.

Run from the repo root:  .venv/bin/python scripts/render_mascot_demo.py
"""

import argparse
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from AppKit import (  # noqa: E402
    NSAttributedString,
    NSBitmapImageRep,
    NSBezierPath,
    NSColor,
    NSDeviceRGBColorSpace,
    NSFont,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSGraphicsContext,
    NSPNGFileType,
    NSPoint,
    NSRect,
    NSSize,
)

import Quartz  # noqa: E402

import overlay  # noqa: E402

FPS = 30                    # the overlay's NSTimer rate
VIEW_W, VIEW_H = 460, 420   # points; the real view is the whole screen
SCALE = 2                   # a Retina display


def make_view(mascot):
    view = overlay.MascotView.alloc().initWithFrame_(
        NSRect(NSPoint(0, 0), NSSize(VIEW_W, VIEW_H)))
    view.use_mascot(mascot)
    return view


def backdrop(w, h):
    """A dark editor-like screen with a few lines of 'text', so the overlay is
    seen over work the way it is in use (the overlay itself is transparent)."""
    NSColor.colorWithCalibratedRed_green_blue_alpha_(0.12, 0.13, 0.16, 1.0).set()
    NSBezierPath.fillRect_(NSRect(NSPoint(0, 0), NSSize(w, h)))
    NSColor.colorWithCalibratedRed_green_blue_alpha_(0.55, 0.58, 0.66, 0.22).set()
    y = h - 34
    widths = [0.62, 0.81, 0.44, 0.73, 0.58, 0.86, 0.39, 0.69, 0.52, 0.77, 0.6, 0.48]
    for i, frac in enumerate(widths):
        NSBezierPath.fillRect_(NSRect(NSPoint(28, y), NSSize((w - 56) * frac, 7)))
        y -= 22 if i % 4 != 3 else 34
        if y < 20:
            break


def timer_label(seconds):
    """The demo's own clock, top right: what the overlay's per-recording clock reads."""
    text = f"\u25cf REC 0:{int(seconds):02d}"
    attrs = {
        NSFontAttributeName: NSFont.monospacedDigitSystemFontOfSize_weight_(15, 0.3),
        NSForegroundColorAttributeName:
            NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.42, 0.42, 0.95),
    }
    label = NSAttributedString.alloc().initWithString_attributes_(text, attrs)
    label.drawAtPoint_(NSPoint(VIEW_W - 112, VIEW_H - 30))


def render(view, path, clock=None):
    """Draw the view into a SCALE x bitmap over the backdrop, save as PNG."""
    rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None, VIEW_W * SCALE, VIEW_H * SCALE, 8, 4, True, False,
        NSDeviceRGBColorSpace, 0, 0)
    rep.setSize_(NSSize(VIEW_W, VIEW_H))
    ctx = NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.setCurrentContext_(ctx)
    try:
        backdrop(VIEW_W, VIEW_H)
        # The view draws into its own transparency layer, composited over the
        # backdrop, the way the transparent window is composited over the screen.
        cg = ctx.CGContext()
        Quartz.CGContextBeginTransparencyLayer(cg, None)
        view.drawRect_(view.bounds())
        Quartz.CGContextEndTransparencyLayer(cg)
        if clock is not None:
            timer_label(clock)
    finally:
        NSGraphicsContext.restoreGraphicsState()
    data = rep.representationUsingType_properties_(NSPNGFileType, {})
    data.writeToFile_atomically_(path, True)


def recording_still(mascot, path, level=0.85, seconds=6.0):
    """Mid-recording: `seconds` into a dictation, talking at `level`."""
    view = make_view(mascot)
    view.setLevel_(level)
    for _ in range(int(seconds * FPS)):
        view.step(1.0 / FPS)
    render(view, path)


def speech_level(t, rng_seed=7):
    """A made-up, speech-like mic level at t seconds: syllables at about 4 a
    second, louder words, and a short pause every few seconds."""
    rng = random.Random(rng_seed + int(t * 4))
    syllable = 0.5 + 0.5 * math.sin(t * 2 * math.pi * 4.1) ** 2
    word = 0.55 + 0.45 * abs(math.sin(t * 2 * math.pi * 0.7 + 1.3))
    pause = 0.15 if (t % 4.3) > 3.75 else 1.0
    return max(0.0, min(1.0, syllable * word * pause * (0.85 + 0.3 * rng.random())))


def recording_frames(folder, seconds=14.6, lead=0.35, tail=0.6):
    """PNG frames of one recording that runs past the 10 s evolution, with the
    blank screen either side, as the overlay is shown and hidden."""
    view = overlay.MascotView.alloc().initWithFrame_(
        NSRect(NSPoint(0, 0), NSSize(VIEW_W, VIEW_H)))
    view.start_recording("pikachu", overlay.EVOLUTIONS["pikachu"])   # show()
    n = 0

    def blank():
        nonlocal n
        render_blank(os.path.join(folder, f"f{n:04d}.png"))
        n += 1

    for _ in range(int(lead * FPS)):
        blank()
    for i in range(int(round(seconds * FPS))):
        t = i / FPS
        view.setLevel_(speech_level(t))       # what the recorder streams in
        render(view, os.path.join(folder, f"f{n:04d}.png"), clock=t)
        n += 1
        view.step(1.0 / FPS)                  # the overlay's NSTimer tick
    for _ in range(int(tail * FPS)):
        blank()
    return n


def render_blank(path):
    rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None, VIEW_W * SCALE, VIEW_H * SCALE, 8, 4, True, False,
        NSDeviceRGBColorSpace, 0, 0)
    rep.setSize_(NSSize(VIEW_W, VIEW_H))
    ctx = NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep)
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.setCurrentContext_(ctx)
    try:
        backdrop(VIEW_W, VIEW_H)
    finally:
        NSGraphicsContext.restoreGraphicsState()
    rep.representationUsingType_properties_(NSPNGFileType, {}).writeToFile_atomically_(path, True)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=os.path.join(REPO, "demo"))
    ap.add_argument("--frames", help="keep the PNG frames in this folder")
    ap.add_argument("--no-mp4", action="store_true")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    recording_still("pikachu", os.path.join(args.out, "pikachu-recording.png"))
    recording_still("raichu", os.path.join(args.out, "raichu-recording.png"))
    print("stills written")

    folder = args.frames or tempfile.mkdtemp(prefix="evolve-frames-")
    os.makedirs(folder, exist_ok=True)
    n = recording_frames(folder)
    print(f"{n} recording frames in {folder}")

    if shutil.which("ffmpeg"):
        frames = os.path.join(folder, "f%04d.png")
        gif = os.path.join(args.out, "pikachu-evolves.gif")
        subprocess.run([
            # 15 fps keeps the 15 s GIF to a few MB; the MP4 has all 30
            "ffmpeg", "-v", "error", "-y", "-framerate", str(FPS), "-i", frames,
            "-vf", f"fps=15,scale={VIEW_W}:-1:flags=lanczos,split[a][b];"
                   "[a]palettegen=stats_mode=full[p];[b][p]paletteuse=dither=sierra2_4a",
            "-loop", "0", gif], check=True)
        print(f"wrote {gif}")
        if not args.no_mp4:
            mp4 = os.path.join(args.out, "pikachu-evolves.mp4")
            subprocess.run([
                "ffmpeg", "-v", "error", "-y", "-framerate", str(FPS), "-i", frames,
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "20",
                "-movflags", "+faststart", mp4], check=True)
            print(f"wrote {mp4}")
    else:
        print("ffmpeg not found: frames only")
    if not args.frames:
        shutil.rmtree(folder, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

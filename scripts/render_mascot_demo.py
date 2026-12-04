#!/usr/bin/env python3
"""Render the mascot overlay offscreen with the app's real drawing code (#1169).

No window, no hotkey, no speech model: a MascotView (overlay.py) is drawn
straight into a bitmap, tick by tick, exactly as the live NSTimer drives it.
Writes, under demo/ by default:

    pikachu-evolves.gif   the evolution, as the overlay plays it after the
                          1,000th dictation (blank before and after: the
                          overlay is only on screen for the animation)
    pikachu-evolves.mp4   the same, sharper (needs ffmpeg)
    pikachu-recording.png Pikachu mid-recording, talking loudly
    raichu-recording.png  Raichu mid-recording, same level and moment

Run from the repo root:  .venv/bin/python scripts/render_mascot_demo.py
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from AppKit import (  # noqa: E402
    NSBitmapImageRep,
    NSBezierPath,
    NSColor,
    NSDeviceRGBColorSpace,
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


def render(view, path):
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


def evolution_frames(folder, lead=0.35, tail=0.6):
    """PNG frames of the evolution, with the blank screen either side."""
    view = make_view("pikachu")
    n = 0

    def blank():
        nonlocal n
        render_blank(os.path.join(folder, f"f{n:04d}.png"))
        n += 1

    for _ in range(int(lead * FPS)):
        blank()
    view.begin_evolution("pikachu", "raichu", overlay.EVOLUTION_SECONDS)
    steps = int(round(overlay.EVOLUTION_SECONDS * FPS))
    for _ in range(steps):
        render(view, os.path.join(folder, f"f{n:04d}.png"))
        n += 1
        view.step(1.0 / FPS)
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
    n = evolution_frames(folder)
    print(f"{n} evolution frames in {folder}")

    if shutil.which("ffmpeg"):
        frames = os.path.join(folder, "f%04d.png")
        gif = os.path.join(args.out, "pikachu-evolves.gif")
        subprocess.run([
            "ffmpeg", "-v", "error", "-y", "-framerate", str(FPS), "-i", frames,
            "-vf", f"scale={VIEW_W}:-1:flags=lanczos,split[a][b];"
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

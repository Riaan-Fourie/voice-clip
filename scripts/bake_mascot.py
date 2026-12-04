#!/usr/bin/env python3
"""Bake a mascot's per-frame cheek anchors offline (Jarvis #273, #1169).

The overlay draws lightning from each mascot's cheeks, and the cheeks move
from frame to frame. Finding them at runtime would mean image analysis on
every recording, so they are found once, here, and written next to the GIF:

    assets/<name>/mascot.gif     the looping animation
    assets/<name>/anchors.json   frame size, effect, per-frame delay + anchors

Detectors, one per mascot style:

  red     Pikachu. The near cheek is the largest red blob; the far cheek is
          the red blob furthest from it, since the red mouth sits between
          the two (#273).
  yellow  Raichu. The cheeks are yellow circles on an orange face, but the ears
          and the tail bolt are yellow as well. The red mouth is the reference:
          the cheeks are the round yellow blobs nearest it.

Always check the result by eye with --crosshair: it writes a sheet of every
frame with a crosshair on each anchor. The anchors are only right when every
crosshair sits on a cheek.

Usage (run from the repo root, with the app's venv; needs numpy and pyobjc):

  # Raichu: fetch-free; --source is the GIPHY download, resized and thinned here
  .venv/bin/python scripts/bake_mascot.py raichu --detect yellow \\
      --source ~/Downloads/Kumur5n4lxLkTaQ1Ep.gif --size 240 --every 2 \\
      --crosshair /tmp/raichu-crosshair.png

  # Pikachu: re-detect from the committed GIF and compare, writing nothing
  .venv/bin/python scripts/bake_mascot.py pikachu --detect red --speedup 1.4 --check

Only the GIF's own frames are used; ffmpeg is needed only with --source.
"""

import argparse
import json
import os
import subprocess
import sys
from collections import deque

import numpy as np
import Quartz
from Foundation import NSURL

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(REPO, "assets")

# Lightning style per mascot, used when a mascot has no anchors.json yet (an
# existing one keeps its own). Multipliers on Pikachu's original look (#273):
# bolts = how many, width = how thick, length = how far, glow = how bright,
# arc_at = how loud before an arc jumps cheek to cheek, fan = which way the
# bolts point (overlay.py). Raichu throws a stronger halo, but it stays a halo
# around the body, never the screen (#276).
DEFAULT_EFFECTS = {
    "pikachu": {"type": "lightning", "bolts": 1.0, "width": 1.0, "length": 1.0, "glow": 1.0,
                "arc_at": 0.75, "fan": "body"},
    "raichu": {"type": "lightning", "bolts": 1.5, "width": 1.4, "length": 1.05, "glow": 1.3,
               "arc_at": 0.5, "fan": "sideways"},
}


# --- decoding ---------------------------------------------------------------

def decode_gif(path):
    """Every frame as an HxWx4 uint8 array (straight RGBA), plus delays (s).

    ImageIO hands back fully composited frames, the same ones the app draws."""
    src = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(path), None)
    if src is None:
        raise SystemExit(f"cannot open {path}")
    cs = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
    frames, delays = [], []
    for i in range(Quartz.CGImageSourceGetCount(src)):
        img = Quartz.CGImageSourceCreateImageAtIndex(src, i, None)
        w, h = Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)
        ctx = Quartz.CGBitmapContextCreate(
            None, w, h, 8, w * 4, cs, Quartz.kCGImageAlphaPremultipliedLast)
        Quartz.CGContextDrawImage(ctx, Quartz.CGRectMake(0, 0, w, h), img)
        data = Quartz.CGDataProviderCopyData(
            Quartz.CGImageGetDataProvider(Quartz.CGBitmapContextCreateImage(ctx)))
        a = np.frombuffer(bytes(data), dtype=np.uint8).reshape(h, w, 4).astype(np.float32)
        alpha = a[..., 3:4]
        rgb = np.where(alpha > 0, a[..., :3] * 255.0 / np.maximum(alpha, 1), 0)
        frames.append(np.concatenate([rgb, alpha], axis=2).clip(0, 255).astype(np.uint8))
        props = Quartz.CGImageSourceCopyPropertiesAtIndex(src, i, None) or {}
        gif = props.get(Quartz.kCGImagePropertyGIFDictionary, {}) or {}
        d = gif.get(Quartz.kCGImagePropertyGIFUnclampedDelayTime) or \
            gif.get(Quartz.kCGImagePropertyGIFDelayTime) or 0.08
        delays.append(float(d))
    return frames, delays


# --- blobs ------------------------------------------------------------------

def blobs(mask, min_area):
    """4-connected components of a boolean mask, as a list of dicts.

    Hand-rolled (no scipy in the app's venv); the masks are a few thousand
    pixels, so a BFS is instant."""
    h, w = mask.shape
    seen = np.zeros_like(mask, dtype=bool)
    out = []
    for y0, x0 in zip(*np.nonzero(mask)):
        if seen[y0, x0]:
            continue
        q = deque([(y0, x0)])
        seen[y0, x0] = True
        pts = []
        while q:
            y, x = q.popleft()
            pts.append((y, x))
            for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    q.append((ny, nx))
        if len(pts) < min_area:
            continue
        ys = np.array([p[0] for p in pts])
        xs = np.array([p[1] for p in pts])
        bw, bh = xs.max() - xs.min() + 1, ys.max() - ys.min() + 1
        out.append({
            "area": len(pts),
            "cx": float(xs.mean()), "cy": float(ys.mean()),
            "fill": len(pts) / float(bw * bh),      # 0.785 for a disc
            "aspect": max(bw, bh) / float(min(bw, bh)),
        })
    return out


def _opaque(f):
    return f[..., 3] > 128


def _red(f):
    """Saturated red, shaded red included: the far cheek sits in shadow."""
    r, g, b = (f[..., i].astype(int) for i in range(3))
    return _opaque(f) & (r >= 90) & (g <= 0.55 * r) & (b <= 0.55 * r)


def _yellow(f):
    r, g, b = (f[..., i].astype(int) for i in range(3))
    return _opaque(f) & (r >= 150) & (g >= 0.82 * r) & (b <= 90)


# --- detectors --------------------------------------------------------------

def detect_red(f):
    """Pikachu: the cheeks are red, and so is the open mouth (#273).

    The near cheek is always the largest red blob. The far cheek is in shadow
    and can be smaller than the mouth, so size cannot pick it; but the mouth
    always sits between the cheeks, so the far cheek is the red blob furthest
    from the near one across the face."""
    h, w = f.shape[:2]
    found = sorted(blobs(_red(f), min_area=max(4, (w * h) // 20000)),
                   key=lambda b: -b["area"])
    if not found:
        return []
    near = found[0]
    rest = [b for b in found[1:] if abs(b["cx"] - near["cx"]) > 0.08 * w]
    picked = [near]
    if rest:
        picked.append(max(rest, key=lambda b: abs(b["cx"] - near["cx"])))
    return sorted(picked, key=lambda b: b["cx"])


def detect_yellow(f):
    """Raichu: round yellow blobs nearest the red mouth.

    The ears and the tail bolt are yellow too, but they are long, thin and far
    from the mouth. A cheek is a compact blob within a fifth of the frame of
    it: a disc when it faces us, a crescent (aspect up to 3) when it turns."""
    h, w = f.shape[:2]
    mouth = sorted(blobs(_red(f), min_area=3), key=lambda b: -b["area"])
    if not mouth:
        return []
    mx, my = mouth[0]["cx"], mouth[0]["cy"]
    cands = []
    for b in blobs(_yellow(f), min_area=max(6, (w * h) // 6000)):
        dist = np.hypot(b["cx"] - mx, b["cy"] - my)
        if dist > 0.22 * w or b["aspect"] > 3.0 or b["fill"] < 0.45:
            continue
        cands.append((dist, b))
    cands.sort(key=lambda c: c[0])
    picked = []
    for _, b in cands:
        # one cheek per side of the mouth, never two on the same side
        side = b["cx"] < mx
        if any((p["cx"] < mx) == side for p in picked):
            continue
        picked.append(b)
        if len(picked) == 2:
            break
    return sorted(picked, key=lambda b: b["cx"])


DETECTORS = {"red": detect_red, "yellow": detect_yellow}


# --- outputs ----------------------------------------------------------------

def crosshair_sheet(frames, anchors, path, cols=8, scale=1):
    """Every frame on a dark tile with a crosshair on each anchor, as a PNG."""
    h, w = frames[0].shape[:2]
    rows = (len(frames) + cols - 1) // cols
    sheet = np.zeros((rows * h, cols * w, 4), dtype=np.uint8)
    sheet[...] = (34, 34, 40, 255)
    for i, (f, an) in enumerate(zip(frames, anchors)):
        y0, x0 = (i // cols) * h, (i % cols) * w
        tile = sheet[y0:y0 + h, x0:x0 + w]
        a = f[..., 3:4].astype(np.float32) / 255.0
        tile[..., :3] = (f[..., :3] * a + tile[..., :3] * (1 - a)).astype(np.uint8)
        for (nx, ny) in an:
            cx, cy = int(round(nx * w)), int(round(ny * h))
            arm = max(6, w // 24)
            for d in range(-arm, arm + 1):
                for t in (-1, 0, 1):
                    for (yy, xx) in ((cy + t, cx + d), (cy + d, cx + t)):
                        if 0 <= yy < h and 0 <= xx < w:
                            tile[yy, xx, :3] = (0, 255, 255)
    cs = Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB)
    H, W = sheet.shape[:2]
    provider = Quartz.CGDataProviderCreateWithCFData(sheet.tobytes())
    img = Quartz.CGImageCreate(W, H, 8, 32, W * 4, cs,
                               Quartz.kCGImageAlphaPremultipliedLast,
                               provider, None, False, Quartz.kCGRenderingIntentDefault)
    url = NSURL.fileURLWithPath_(os.path.abspath(path))
    dest = Quartz.CGImageDestinationCreateWithURL(url, "public.png", 1, None)
    Quartz.CGImageDestinationAddImage(dest, img, None)
    if not Quartz.CGImageDestinationFinalize(dest):
        raise SystemExit(f"could not write {path}")


def gif_delays_of(path):
    """Per-frame delays (s) of a GIF, read from its metadata only."""
    src = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(path), None)
    out = []
    for i in range(Quartz.CGImageSourceGetCount(src)):
        props = Quartz.CGImageSourceCopyPropertiesAtIndex(src, i, None) or {}
        gif = props.get(Quartz.kCGImagePropertyGIFDictionary, {}) or {}
        out.append(float(gif.get(Quartz.kCGImagePropertyGIFUnclampedDelayTime)
                         or gif.get(Quartz.kCGImagePropertyGIFDelayTime) or 0.08))
    return out


def write_meta(meta, path):
    """anchors.json with one line per frame, so a diff shows which frames moved."""
    head = {k: v for k, v in meta.items() if k != "frames"}
    lines = ["{"]
    for k, v in head.items():
        lines.append(f"  {json.dumps(k)}: {json.dumps(v)},")
    lines.append('  "frames": [')
    rows = [f"    {json.dumps(fr)}" for fr in meta["frames"]]
    lines.append(",\n".join(rows))
    lines.append("  ]")
    lines.append("}")
    with open(path, "w") as fh:
        fh.write("\n".join(lines) + "\n")


def resize_source(source, out_gif, size, every):
    """Thin and resize a downloaded sticker into the asset GIF with ffmpeg.

    A 240 px frame is the overlay's 118 pt mascot at 2x; keeping every other
    frame halves the decoded memory the app holds (frames are cached)."""
    vf = (f"select='not(mod(n\\,{every}))',scale={size}:{size}:flags=lanczos,"
          "split[a][b];[a]palettegen=reserve_transparent=1:stats_mode=full[p];"
          "[b][p]paletteuse=alpha_threshold=128:dither=none")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", source, "-vf", vf,
                    "-fps_mode", "vfr", "-loop", "0", out_gif], check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("name", help="mascot folder under assets/, e.g. raichu")
    ap.add_argument("--detect", choices=sorted(DETECTORS), required=True)
    ap.add_argument("--source", help="downloaded GIF to resize into the asset")
    ap.add_argument("--source-url", help="where the source came from (recorded)")
    ap.add_argument("--size", type=int, default=240)
    ap.add_argument("--every", type=int, default=1, help="keep every Nth frame")
    ap.add_argument("--speedup", type=float, default=1.0,
                    help="play faster than the GIF's own delays")
    ap.add_argument("--crosshair", help="write a crosshair check sheet here")
    ap.add_argument("--check", action="store_true",
                    help="compare with the committed anchors.json, write nothing")
    args = ap.parse_args()

    folder = os.path.join(ASSETS, args.name)
    gif = os.path.join(folder, "mascot.gif")
    meta_path = os.path.join(folder, "anchors.json")
    os.makedirs(folder, exist_ok=True)
    source_delays = None
    if args.source:
        if args.check:
            raise SystemExit("--check reads the committed GIF; drop --source")
        source = os.path.expanduser(args.source)
        resize_source(source, gif, args.size, args.every)
        source_delays = gif_delays_of(source)

    frames, gif_delays = decode_gif(gif)
    if source_delays:
        # Each kept frame stands for `every` source frames, so it lasts their
        # combined time. (ffmpeg shortens the last one, which hitches the loop.)
        gif_delays = [sum(source_delays[i * args.every:(i + 1) * args.every])
                      for i in range(len(frames))]
    detect = DETECTORS[args.detect]
    anchors, report = [], []
    h, w = frames[0].shape[:2]
    for i, f in enumerate(frames):
        found = detect(f)
        anchors.append([[round(b["cx"] / w, 4), round(b["cy"] / h, 4)] for b in found])
        report.append(len(found))
    print(f"{args.name}: {len(frames)} frames, {w}x{h}; anchors per frame: {report}")

    if args.crosshair:
        crosshair_sheet(frames, anchors, args.crosshair)
        print(f"crosshair sheet: {args.crosshair}")

    old = {}
    if os.path.exists(meta_path):
        with open(meta_path) as fh:
            old = json.load(fh)

    if args.check:
        worst = 0.0
        for i, (new, prev) in enumerate(zip(anchors, old.get("frames", []))):
            pa = prev.get("anchors", [])
            if len(pa) != len(new):
                print(f"frame {i}: {len(new)} anchors now, {len(pa)} committed")
                continue
            for a, b in zip(new, pa):
                worst = max(worst, abs(a[0] - b[0]), abs(a[1] - b[1]))
        print(f"largest difference from the committed anchors: {worst:.4f} of the frame")
        return 0

    meta = {
        "name": args.name,
        "source": args.source_url or old.get("source", ""),
        "frame_size": [w, h],
        "speedup": args.speedup,
        "effect": old.get("effect") or DEFAULT_EFFECTS.get(args.name, DEFAULT_EFFECTS["pikachu"]),
        "frames": [{"delay": round(d / args.speedup, 4), "anchors": a}
                   for d, a in zip(gif_delays, anchors)],
    }
    write_meta(meta, meta_path)
    print(f"wrote {meta_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

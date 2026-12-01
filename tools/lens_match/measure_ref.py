#!/usr/bin/env python3
"""
measure_ref.py - measure ghosts on reference frames for the lens matcher.

Semi-automatic: a spec file names each frame, an optional light-off frame
of the same setup, a hint for the light position and a box around each
ghost the artist (or Claude) picked.  For every ghost it measures, after
subtracting the light-off frame (when given) and the median of the box
border (local haze):

    centre (frame widths from the frame centre, +y up), RMS size sx/sy,
    aspect, energy (sum of linear luminance), mean RGB colour

The light position is the centroid of the clipped pixels near the hint.
Frames are decoded from sRGB/Rec.709 display values to approximately
linear; brightness from 8-bit clipped video is only a rough guide.

Spec (JSON):
  {"image_dir": "...", "pattern": "hawk_lenses_v001_%04d.png",
   "active": [x0, y0, x1, y1],             # picture area in pixels (inclusive)
   "frames": [{"on": 47, "off": 50, "light": [950, 385],
               "ghosts": {"A": [x0, y0, x1, y1], ...}}, ...]}

Usage:
  python3 measure_ref.py spec.json > measured.json
  python3 measure_ref.py spec.json --sheet sheet.jpg   # boxes + centres drawn
  python3 measure_ref.py spec.json --jitter            # repeatability check
"""

import json
import math
import os
import random
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageFont


def load_lin(path):
    a = np.asarray(Image.open(path).convert('RGB')).astype(np.float32) / 255.0
    return np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)


def find_light(img, hint, r=80):
    x, y = int(hint[0]), int(hint[1])
    y0, y1 = max(0, y - r), min(img.shape[0], y + r + 1)
    x0, x1 = max(0, x - r), min(img.shape[1], x + r + 1)
    sub = img[y0:y1, x0:x1].max(axis=2)
    m = sub >= 0.97
    if m.sum() < 3:
        m = sub >= sub.max() * 0.95
    ys, xs = np.nonzero(m)
    return float(xs.mean() + x0), float(ys.mean() + y0), int(m.sum())


LUMA = np.array([0.2126, 0.7152, 0.0722])


def measure_box(img, box, frac=0.25, band=4):
    """Shape of one ghost inside box.  The local haze is modelled as a
    plane fitted to a band of pixels along the box edge and subtracted.
    Pixels brighter than `frac` of the ghost's level (90th percentile in
    the box) form the ghost's footprint; centre and RMS size are its
    unweighted moments, so a bright streak crossing a faint oval doesn't
    shrink the oval.  Energy is the summed residual in the box."""
    x0, y0, x1, y1 = [int(round(v)) for v in box]
    sub = img[y0:y1 + 1, x0:x1 + 1].astype(np.float64)
    h, w = sub.shape[:2]
    ys, xs = np.mgrid[0:h, 0:w]
    edge = (ys < band) | (ys >= h - band) | (xs < band) | (xs >= w - band)
    A = np.stack([np.ones(edge.sum()), xs[edge], ys[edge]], 1)
    coef, *_ = np.linalg.lstsq(A, sub[edge], rcond=None)
    bg = coef[0] + xs[..., None] * coef[1] + ys[..., None] * coef[2]
    d = np.clip(sub - bg, 0, None)
    lum = d @ LUMA
    inner = lum[~edge]
    if inner.size == 0:
        return None
    peak = np.percentile(inner, 90)
    if peak <= 0:
        return None
    wgt = np.where((lum > frac * peak) & ~edge, 1.0, 0.0)
    tot = wgt.sum()
    if tot <= 0:
        return None
    cx = (wgt * xs).sum() / tot
    cy = (wgt * ys).sum() / tot
    sx = math.sqrt(max((wgt * (xs - cx) ** 2).sum() / tot, 0.25))
    sy = math.sqrt(max((wgt * (ys - cy) ** 2).sum() / tot, 0.25))
    rgb = (d * (wgt > 0)[..., None]).sum(axis=(0, 1))
    return {'px': [cx + x0, cy + y0], 'sx_px': sx, 'sy_px': sy, 'energy': float(lum[~edge].sum()),
            'peak': float(peak), 'rgb': [float(c / max(rgb.sum(), 1e-12)) for c in rgb]}


def to_frame(spec, x, y):
    ax0, ay0, ax1, ay1 = spec['active']
    w = ax1 - ax0 + 1
    cx, cy = (ax0 + ax1) / 2.0, (ay0 + ay1) / 2.0
    return (x - cx) / w, -(y - cy) / w


def measure(spec, jitter=None):
    w = spec['active'][2] - spec['active'][0] + 1
    out = []
    for fr in spec['frames']:
        path = os.path.join(spec['image_dir'], spec['pattern'] % fr['on'])
        on = load_lin(path)
        img = on
        if fr.get('off'):
            img = np.clip(on - load_lin(os.path.join(spec['image_dir'], spec['pattern'] % fr['off'])), 0, None)
        lx, ly, nsat = find_light(on, fr['light'])
        rec = {'on': fr['on'], 'off': fr.get('off'), 'light_px': [lx, ly], 'light_sat_px': nsat,
               'light': to_frame(spec, lx, ly), 'ghosts': {}}
        for gid, box in fr['ghosts'].items():
            if jitter:
                bw, bh = box[2] - box[0], box[3] - box[1]
                s = jitter.uniform(0.85, 1.15)
                dx, dy = jitter.uniform(-0.08, 0.08) * bw, jitter.uniform(-0.08, 0.08) * bh
                cxb, cyb = (box[0] + box[2]) / 2 + dx, (box[1] + box[3]) / 2 + dy
                box = [cxb - bw * s / 2, cyb - bh * s / 2, cxb + bw * s / 2, cyb + bh * s / 2]
                box = [max(0, box[0]), max(0, box[1]), min(on.shape[1] - 1, box[2]), min(on.shape[0] - 1, box[3])]
            m = measure_box(img, box)
            if m is None:
                continue
            fx, fy = to_frame(spec, *m['px'])
            m.update({'pos': [fx, fy], 'sx': m['sx_px'] / w, 'sy': m['sy_px'] / w,
                      'size': math.sqrt(m['sx_px'] * m['sy_px']) / w,
                      'aspect': m['sx_px'] / m['sy_px'], 'box': [float(v) for v in box]})
            rec['ghosts'][gid] = m
        out.append(rec)
    return out


def _font(size):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:          # Pillow < 10.1
        return ImageFont.load_default()


def sheet(spec, res, path, width=960):
    tiles = []
    big, small = _font(40), _font(30)
    for fr, rec in zip(spec['frames'], res):
        im = Image.open(os.path.join(spec['image_dir'], spec['pattern'] % fr['on'])).convert('RGB')
        d = ImageDraw.Draw(im)
        lx, ly = rec['light_px']
        d.ellipse([lx - 12, ly - 12, lx + 12, ly + 12], outline=(255, 0, 0), width=3)
        for gid, g in rec['ghosts'].items():
            d.rectangle(g['box'], outline=(255, 255, 0), width=2)
            cx, cy = g['px']
            d.ellipse([cx - 2 * g['sx_px'], cy - 2 * g['sy_px'], cx + 2 * g['sx_px'], cy + 2 * g['sy_px']],
                      outline=(0, 255, 255), width=2)
            d.text((g['box'][0] + 6, g['box'][1] + 2), gid, fill=(255, 255, 0), font=big)
        d.text((20, 150), '%s  frame %d%s' % (fr.get('lens', ''), fr['on'],
                                             ' minus %d' % fr['off'] if fr.get('off') else ''),
               fill=(255, 255, 0), font=small)
        a = spec['active']
        im = im.crop((a[0], a[1], a[2] + 1, a[3] + 1))
        tiles.append(im.resize((width, int(width * im.size[1] / im.size[0]))))
    cols = 2
    rows = (len(tiles) + cols - 1) // cols
    th = tiles[0].size[1]
    out = Image.new('RGB', (cols * width, rows * th))
    for i, t in enumerate(tiles):
        out.paste(t, ((i % cols) * width, (i // cols) * th))
    out.save(path, quality=85)


def main():
    spec = json.load(open(sys.argv[1]))
    if '--jitter' in sys.argv:
        base = measure(spec)
        rng = random.Random(1)
        runs = [measure(spec, rng) for _ in range(20)]
        print('frame ghost  position spread (% width) rms/max   size spread (%) rms/max   aspect spread (%) rms/max')
        rms = lambda v: 100 * math.sqrt(sum(x * x for x in v) / len(v))
        for i, rec in enumerate(base):
            for gid, g in rec['ghosts'].items():
                ps = [math.hypot(r[i]['ghosts'][gid]['pos'][0] - g['pos'][0],
                                 r[i]['ghosts'][gid]['pos'][1] - g['pos'][1])
                      for r in runs if gid in r[i]['ghosts']]
                ss = [abs(math.log(r[i]['ghosts'][gid]['size'] / g['size'])) for r in runs if gid in r[i]['ghosts']]
                aa = [abs(math.log(r[i]['ghosts'][gid]['aspect'] / g['aspect'])) for r in runs if gid in r[i]['ghosts']]
                print('%5d %-5s  %5.2f / %5.2f        %5.1f / %5.1f        %5.1f / %5.1f' % (
                    rec['on'], gid, rms(ps), 100 * max(ps), rms(ss), 100 * max(ss), rms(aa), 100 * max(aa)))
        return
    res = measure(spec)
    if '--sheet' in sys.argv:
        sheet(spec, res, sys.argv[sys.argv.index('--sheet') + 1])
    json.dump(res, sys.stdout, indent=1)


if __name__ == '__main__':
    main()

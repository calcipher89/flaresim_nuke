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


def _components(mask):
    """Label 4-connected components of a boolean mask (pure numpy/python)."""
    h, w = mask.shape
    lab = np.zeros((h, w), np.int32)
    flat = mask.ravel()
    lf = lab.ravel()
    n = 0
    for start in np.flatnonzero(flat):
        if lf[start]:
            continue
        n += 1
        stack = [start]
        lf[start] = n
        while stack:
            i = stack.pop()
            y, x = divmod(i, w)
            for j, ok in ((i - w, y > 0), (i + w, y < h - 1), (i - 1, x > 0), (i + 1, x < w - 1)):
                if ok and flat[j] and not lf[j]:
                    lf[j] = n
                    stack.append(j)
    return lab, n


def _blur(a, r):
    """Box blur of a 2D array, radius r (edge-normalised)."""
    if r <= 0:
        return a
    k = 2 * r + 1
    def run(x, axis):
        c = np.cumsum(np.pad(x, [(r + 1, r) if ax == axis else (0, 0) for ax in range(2)],
                             mode='edge'), axis=axis)
        sl_hi = [slice(None)] * 2
        sl_lo = [slice(None)] * 2
        sl_hi[axis] = slice(k, None)
        sl_lo[axis] = slice(0, -k)
        return (c[tuple(sl_hi)] - c[tuple(sl_lo)]) / k
    return run(run(a, 0), 1)


def find_light(img, hint, r=80):
    """Centre of the clipped blob nearest the hint (the torch disc), not of
    every clipped pixel in the window, which would include the streak."""
    x, y = int(hint[0]), int(hint[1])
    y0, y1 = max(0, y - r), min(img.shape[0], y + r + 1)
    x0, x1 = max(0, x - r), min(img.shape[1], x + r + 1)
    sub = img[y0:y1, x0:x1].max(axis=2)
    m = sub >= 0.97
    if m.sum() < 3:
        m = sub >= sub.max() * 0.95
    lab, n = _components(m)
    best, best_score = None, -1
    for k in range(1, n + 1):
        ys, xs = np.nonzero(lab == k)
        # big and compact beats long and thin (the streak)
        span = max(np.ptp(xs) + 1, np.ptp(ys) + 1)
        score = len(xs) / span
        if score > best_score:
            best, best_score = (xs, ys), score
    xs, ys = best
    # The disc: keep the part of the blob within one blob-height of its
    # densest column, so an attached streak doesn't pull the centre.
    hgt = np.ptp(ys) + 1
    cols = np.bincount(xs - xs.min())
    xc = xs.min() + int(np.argmax(cols))
    keep = np.abs(xs - xc) <= hgt
    return float(xs[keep].mean() + x0), float(ys[keep].mean() + y0), int(keep.sum())


LUMA = np.array([0.2126, 0.7152, 0.0722])


def measure_box(img, box, active, frac=0.3, band=4, blur=4):
    """Shape of one ghost inside box (clipped to the picture area).

    The local haze is a plane fitted to a band along the box sides; sides
    lying on the picture edge are left out of the fit (a ghost clipped by
    the frame edge is brightest there).  The residual is blurred a little
    so thin edges left by subtracting a light-off frame don't count.  The
    footprint is the connected part, nearest the box centre, of pixels
    above `frac` of the robust peak (99th percentile of the blurred
    residual).  Centre and RMS size are the footprint's unweighted moments
    (for a flat ghost these equal the probe's energy-weighted RMS)."""
    ax0, ay0, ax1, ay1 = active
    x0, y0, x1, y1 = [int(round(v)) for v in box]
    x0, y0, x1, y1 = max(x0, ax0), max(y0, ay0), min(x1, ax1), min(y1, ay1)
    sub = img[y0:y1 + 1, x0:x1 + 1].astype(np.float64)
    h, w = sub.shape[:2]
    if h < 2 * band + 3 or w < 2 * band + 3:
        return None
    ys, xs = np.mgrid[0:h, 0:w]
    sides = {'top': (ys < band) & (y0 > ay0), 'bottom': (ys >= h - band) & (y1 < ay1),
             'left': (xs < band) & (x0 > ax0), 'right': (xs >= w - band) & (x1 < ax1)}
    edge = np.zeros((h, w), bool)
    for m in sides.values():
        edge |= m
    if edge.sum() < 10:
        return None
    A = np.stack([np.ones(edge.sum()), xs[edge], ys[edge]], 1)
    coef, *_ = np.linalg.lstsq(A, sub[edge], rcond=None)
    bg = coef[0] + xs[..., None] * coef[1] + ys[..., None] * coef[2]
    d = np.clip(sub - bg, 0, None)
    lum = _blur(d @ LUMA, blur)
    inner = ~edge
    peak = np.percentile(lum[inner], 99)
    if peak <= 0:
        return None
    lab, n = _components((lum > frac * peak) & inner)
    if n == 0:
        return None
    # component nearest the box centre (by its closest pixel), ties -> larger
    cyb, cxb = (h - 1) / 2.0, (w - 1) / 2.0
    best, best_d = 0, None
    for k in range(1, n + 1):
        kys, kxs = np.nonzero(lab == k)
        if len(kxs) < 6:
            continue
        dist = np.min((kxs - cxb) ** 2 + (kys - cyb) ** 2) - 1e-3 * len(kxs)
        if best_d is None or dist < best_d:
            best, best_d = k, dist
    if not best:
        return None
    fp = lab == best
    cnt = fp.sum()
    cx, cy = xs[fp].mean(), ys[fp].mean()
    sx = math.sqrt(max(((xs[fp] - cx) ** 2).mean(), 0.25))
    sy = math.sqrt(max(((ys[fp] - cy) ** 2).mean(), 0.25))
    rgb = d[fp].sum(axis=0)
    return {'px': [cx + x0, cy + y0], 'sx_px': sx, 'sy_px': sy, 'pixels': int(cnt),
            'energy': float((d[fp] @ LUMA).sum()), 'peak': float(peak),
            'touches_edge': bool(fp[:, 0].any() and x0 == ax0 or fp[:, -1].any() and x1 == ax1 or
                                 fp[0].any() and y0 == ay0 or fp[-1].any() and y1 == ay1),
            'rgb': [float(c / max(rgb.sum(), 1e-12)) for c in rgb]}


def _nelder_mead(f, x0, step, iters=400, tol=1e-6):
    n = len(x0)
    pts = [np.array(x0, float)]
    for i in range(n):
        p = np.array(x0, float)
        p[i] += step[i]
        pts.append(p)
    vals = [f(p) for p in pts]
    for _ in range(iters):
        order = np.argsort(vals)
        pts = [pts[i] for i in order]
        vals = [vals[i] for i in order]
        if abs(vals[-1] - vals[0]) <= tol * (abs(vals[0]) + 1e-12):
            break
        c = np.mean(pts[:-1], axis=0)
        xr = c + (c - pts[-1])
        fr = f(xr)
        if fr < vals[0]:
            xe = c + 2 * (c - pts[-1])
            fe = f(xe)
            pts[-1], vals[-1] = (xe, fe) if fe < fr else (xr, fr)
        elif fr < vals[-2]:
            pts[-1], vals[-1] = xr, fr
        else:
            xc = c + 0.5 * (pts[-1] - c)
            fc = f(xc)
            if fc < vals[-1]:
                pts[-1], vals[-1] = xc, fc
            else:
                for i in range(1, len(pts)):
                    pts[i] = pts[0] + 0.5 * (pts[i] - pts[0])
                    vals[i] = f(pts[i])
    i = int(np.argmin(vals))
    return pts[i], vals[i]


def fit_oval(img, box, active, band=4):
    """Fit an ellipse to an oval ghost's rim: maximise the contrast between
    thin rings just inside and just outside the ellipse (medians over 96
    angles, so a streak or residue crossing the rim doesn't count much).
    Ovals have a defined rim but uneven insides, which defeats moment and
    flat-fill fits.  Starts from the artist's box at three sizes.  Returns
    centre and RMS size (semi-axis / 2, the RMS of a uniform ellipse),
    comparable to the probe."""
    ax0, ay0, ax1, ay1 = active
    x0, y0, x1, y1 = [int(round(v)) for v in box]
    x0, y0, x1, y1 = max(x0, ax0), max(y0, ay0), min(x1, ax1), min(y1, ay1)
    sub = img[y0:y1 + 1, x0:x1 + 1].astype(np.float64)
    h, w = sub.shape[:2]
    ys, xs = np.mgrid[0:h, 0:w]
    edge = (((ys < band) & (y0 > ay0)) | ((ys >= h - band) & (y1 < ay1)) |
            ((xs < band) & (x0 > ax0)) | ((xs >= w - band) & (x1 < ax1)))
    A = np.stack([np.ones(edge.sum()), xs[edge], ys[edge]], 1)
    coef, *_ = np.linalg.lstsq(A, sub[edge], rcond=None)
    lum = _blur((sub - (coef[0] + xs[..., None] * coef[1] + ys[..., None] * coef[2])) @ LUMA, 3)
    th = np.linspace(0, 2 * np.pi, 96, endpoint=False)

    def ring(cx, cy, a, b, r):
        X = np.clip((cx + r * a * np.cos(th)).astype(int), 0, w - 1)
        Y = np.clip((cy + r * b * np.sin(th)).astype(int), 0, h - 1)
        return np.median(lum[Y, X])

    def loss(p):
        cx, cy, a, b = p
        if a < 5 or b < 5:
            return 1e9
        ins = np.mean([ring(cx, cy, a, b, r) for r in (0.86, 0.90, 0.94)])
        out = np.mean([ring(cx, cy, a, b, r) for r in (1.06, 1.10, 1.14)])
        return -(ins - out)

    best, val = None, None
    for f in (0.25, 0.35, 0.45):
        st = [(w - 1) / 2.0, (h - 1) / 2.0, f * w, f * h]
        p, v = _nelder_mead(loss, st, [0.1 * st[2], 0.1 * st[3], 0.15 * st[2], 0.15 * st[3]])
        if val is None or v < val:
            best, val = p, v
    cx, cy, a, b = best
    return {'px': [cx + x0, cy + y0], 'sx_px': a / 2, 'sy_px': b / 2, 'rim_contrast': float(-val)}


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
                a = spec['active']
                box = [max(a[0], box[0]), max(a[1], box[1]), min(a[2], box[2]), min(a[3], box[3])]
            m = measure_box(img, box, spec['active'])
            if m is None:
                continue
            manual = fr.get('ellipse', {}).get(gid)
            if manual:                      # artist's ellipse [cx, cy, semi_x, semi_y]
                m.update({'px': manual[:2], 'sx_px': manual[2] / 2, 'sy_px': manual[3] / 2})
                m['method'] = 'manual ellipse'
            elif fr.get('shape', {}).get(gid) == 'oval':
                m.update(fit_oval(img, box, spec['active']))
                m['method'] = 'rim fit'
            else:
                m['method'] = 'footprint'
            fx, fy = to_frame(spec, *m['px'])
            m.update({'pos': [fx, fy], 'sx': m['sx_px'] / w, 'sy': m['sy_px'] / w,
                      'size': math.sqrt(m['sx_px'] * m['sy_px']) / w,
                      'aspect': m['sx_px'] / m['sy_px'], 'box': [float(v) for v in box],
                      'use': fr.get('use', {}).get(gid, 'full')})
            if m['use'] == 'position':      # shape not trustworthy: don't hand it on
                for k in ('sx', 'sy', 'size', 'aspect'):
                    m[k] = None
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
                if g['size'] is None:
                    ss = aa = [0.0]
                else:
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

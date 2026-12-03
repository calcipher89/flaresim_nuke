#!/usr/bin/env python3
"""
measure_look.py - measure the look features of a flare: veil, core, streak, spikes.

The look fitter (fit_look.py) compares these numbers between a reference
frame and a render, so both go through the same code.  All measurements
are on linear light (sRGB decoded), around one light, in picture pixels
(y down), on a picture of the reference's size.

Features (each a plain dict, JSON friendly):
  veil    median RGB in rings around the light (r in px), outside the
          streak's rows: the wide haze and its colour.
  core    the same, finer, for r < 64 px: the hot centre's size.
  streak  per side (left/right) and distance band: peak above the rows
          around it, thickness (FWHM, px), row offset from the light,
          and the RGB on the streak's row.
  spikes  angular profile in two radius bands, minus a 12 deg running
          median: rms (relative to the band's mean), the angles of the
          strongest peaks.  Measures spike/ray detail.

A mask (spec "mask": list of [x0, y0, x1, y1] boxes, picture pixels) hides
things that are not flare, e.g. a person who moved between the light-on
and light-off frames.

    python3 measure_look.py spec.json FRAME          # reference -> JSON
    python3 measure_look.py --image render.exr X,Y   # a render (EXR rgb or layers)
"""

import json
import math
import sys

import numpy as np

VEIL_RINGS = [(64, 128), (128, 256), (256, 400), (400, 700)]
CORE_RINGS = [(4, 8), (8, 16), (16, 32), (32, 64)]
STREAK_BANDS = [(60, 120), (120, 250), (250, 500), (500, 900)]
SPIKE_BANDS = [(25, 60), (60, 140)]
STREAK_HALF = 30          # rows each side of the light searched for the streak
STREAK_ROWS_OUT = 15      # rows at each end of that window taken as background


def srgb_to_lin(a):
    return np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)


def load_png(path, active=None):
    from PIL import Image
    a = np.asarray(Image.open(path).convert('RGB')).astype(np.float64) / 255.0
    if active:
        x0, y0, x1, y1 = active
        a = a[y0:y1 + 1, x0:x1 + 1]
    return srgb_to_lin(a)


def load_exr(path, layer='rgba', size=None):
    """RGB of an EXR (a layer such as 'haze', or the main rgba), float64."""
    import OpenEXR
    f = OpenEXR.File(path)
    (x0, y0), (x1, y1) = f.header()['dataWindow']
    (dx0, dy0), (dx1, dy1) = f.header()['displayWindow']
    ch = f.parts[0].channels
    w, h = size or (dx1 - dx0 + 1, dy1 - dy0 + 1)
    out = np.zeros((h, w, 3))
    if layer == 'rgba' and 'RGBA' in ch:
        px = ch['RGBA'].pixels[..., :3]
        out[y0:y1 + 1, x0:x1 + 1] = px
        return out
    for i, c in enumerate(('red', 'green', 'blue')):
        name = '%s.%s' % (layer, c) if layer != 'rgba' else 'RGB'[i]
        out[y0:y1 + 1, x0:x1 + 1, i] = ch[name].pixels
    return out


def mask_from_boxes(shape, boxes):
    m = np.ones(shape[:2], bool)
    for x0, y0, x1, y1 in boxes or []:
        m[max(0, int(y0)):int(y1) + 1, max(0, int(x0)):int(x1) + 1] = False
    return m


def _rings(img, r, keep, rings):
    out = []
    for r0, r1 in rings:
        m = keep & (r >= r0) & (r < r1)
        if m.sum() < 20:
            out.append({'r': [r0, r1], 'rgb': None, 'n': int(m.sum())})
            continue
        md = np.median(img[m], axis=0)
        out.append({'r': [r0, r1], 'rgb': [float(v) for v in md], 'n': int(m.sum())})
    return out


def _streak(img, lum, lx, ly, keep):
    h, w = lum.shape
    yl = int(round(ly))
    out = []
    for d0, d1 in STREAK_BANDS:
        for side, sgn in (('left', -1), ('right', 1)):
            xs = np.arange(int(round(lx + sgn * d0)), int(round(lx + sgn * d1)), sgn)
            xs = xs[(xs >= 0) & (xs < w)]
            ya, yb = yl - STREAK_HALF, yl + STREAK_HALF + 1
            if len(xs) < 10 or ya < 0 or yb > h:
                out.append({'side': side, 'band': [d0, d1], 'peak': None})
                continue
            win = lum[ya:yb][:, xs]
            k = keep[ya:yb][:, xs]
            col = np.array([np.median(row[kk]) if kk.sum() > 5 else np.nan
                            for row, kk in zip(win, k)])
            if np.isnan(col).sum() > len(col) // 3:
                out.append({'side': side, 'band': [d0, d1], 'peak': None, 'masked': True})
                continue
            col = np.where(np.isnan(col), np.nanmedian(col), col)
            base = float(np.median(np.r_[col[:STREAK_ROWS_OUT], col[-STREAK_ROWS_OUT:]]))
            pk = col - base
            i = int(np.argmax(pk))
            fwhm = int((pk > pk[i] / 2).sum()) if pk[i] > 0 else 0
            row = img[ya + i][xs]
            rk = keep[ya + i][xs]
            rgb = np.median(row[rk], axis=0) if rk.sum() > 5 else np.median(row, axis=0)
            out.append({'side': side, 'band': [d0, d1], 'peak': float(pk[i]), 'dy': i - STREAK_HALF,
                        'fwhm': fwhm, 'base': base, 'rgb': [float(v) for v in rgb]})
    return out


def _running_median_wrap(b, n):
    k = n // 2
    ext = np.r_[b[-k:], b, b[:k]]
    return np.array([np.median(ext[i:i + n]) for i in range(len(b))])


def _spikes(lum, r, th, keep):
    out = []
    for r0, r1 in SPIKE_BANDS:
        m = keep & (r >= r0) & (r < r1)
        a = th[m].astype(int) % 360
        cnt = np.bincount(a, None, 360)
        if (cnt == 0).sum() > 36:
            out.append({'r': [r0, r1], 'rms_rel': None, 'masked_deg': int((cnt == 0).sum())})
            continue
        b = np.bincount(a, lum[m], 360) / np.maximum(cnt, 1)
        b = np.where(cnt == 0, np.median(b[cnt > 0]), b)
        hp = b - _running_median_wrap(b, 13)
        top = np.argsort(hp)[::-1][:8]
        out.append({'r': [r0, r1], 'rms_rel': float(hp.std() / max(b.mean(), 1e-9)),
                    'mean': float(b.mean()), 'top_deg': sorted(int(t) for t in top),
                    'masked_deg': int((cnt == 0).sum())})
    return out


def features(img, light, mask=None):
    """Look features of a linear RGB image (h, w, 3) around light (x, y px, y down)."""
    h, w, _ = img.shape
    lx, ly = light
    yy, xx = np.mgrid[:h, :w]
    r = np.hypot(xx - lx, yy - ly)
    th = np.degrees(np.arctan2(-(yy - ly), xx - lx)) % 360
    keep = np.ones((h, w), bool) if mask is None else mask
    lum = img.mean(axis=2)
    off_streak = keep & (np.abs(yy - ly) > 12)
    return {
        'light': [float(lx), float(ly)],
        'veil': _rings(img, r, off_streak, VEIL_RINGS),
        'core': _rings(img, r, off_streak, CORE_RINGS),
        'streak': _streak(img, lum, lx, ly, keep),
        'spikes': _spikes(lum, r, th, keep),
    }


def reference(spec, frame_no):
    """Linear light-on minus light-off image of a spec frame, its light and mask."""
    fs = next(f for f in spec['frames'] if f['on'] == frame_no)
    pat = spec['image_dir'].rstrip('/') + '/' + spec['pattern']
    active = spec.get('active')
    on = load_png(pat % fs['on'], active)
    img = on - load_png(pat % fs['off'], active) if fs.get('off') else on
    y0 = active[1] if active else 0
    x0 = active[0] if active else 0
    light = (fs['light'][0] - x0, fs['light'][1] - y0)
    boxes = [[b[0] - x0, b[1] - y0, b[2] - x0, b[3] - y0] for b in fs.get('mask', [])]
    return img, light, mask_from_boxes(img.shape, boxes), bool(fs.get('off'))


def compare(ref, ours):
    """Per-feature ratios ours/ref (1 = match) and a few summary numbers."""
    out = {'veil': [], 'core': [], 'streak': [], 'spikes': []}
    for key in ('veil', 'core'):
        for a, b in zip(ref[key], ours[key]):
            if a['rgb'] is None or b['rgb'] is None:
                continue
            ra = np.array(a['rgb']); rb = np.array(b['rgb'])
            out[key].append({'r': a['r'], 'lum_ratio': float(rb.mean() / max(ra.mean(), 1e-9)),
                             'bg_ref': float(ra[2] / max(ra[1], 1e-9)),
                             'bg_ours': float(rb[2] / max(rb[1], 1e-9))})
    for a, b in zip(ref['streak'], ours['streak']):
        if a.get('peak') is None or b.get('peak') is None or a['peak'] <= 0:
            continue
        out['streak'].append({'side': a['side'], 'band': a['band'],
                              'peak_ratio': float(b['peak'] / a['peak']),
                              'fwhm_ref': a['fwhm'], 'fwhm_ours': b['fwhm']})
    for a, b in zip(ref['spikes'], ours['spikes']):
        if a.get('rms_rel') is None or b.get('rms_rel') is None:
            continue
        out['spikes'].append({'r': a['r'], 'rms_ratio': float(b['rms_rel'] / max(a['rms_rel'], 1e-9))})
    logs = [math.log(v['lum_ratio']) for v in out['veil'] + out['core'] if v['lum_ratio'] > 0]
    out['summary'] = {'veil_core_log_rms': float(np.sqrt(np.mean(np.square(logs)))) if logs else None}
    return out


def main(argv):
    if len(argv) >= 3 and argv[0] == '--image':
        img = load_exr(argv[1]) if argv[1].endswith('.exr') else load_png(argv[1])
        light = [float(v) for v in argv[2].split(',')]
        print(json.dumps(features(img, light), indent=1))
        return 0
    if len(argv) < 2:
        print(__doc__)
        return 1
    spec = json.load(open(argv[0], encoding='utf-8'))
    img, light, mask, has_off = reference(spec, int(argv[1]))
    feat = features(img, light, mask)
    feat['has_off'] = has_off
    print(json.dumps(feat, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))

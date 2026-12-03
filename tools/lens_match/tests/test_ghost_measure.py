#!/usr/bin/env python3
"""
test_ghost_measure.py - the Lens Search node's pure-Python measuring
(nuke/FlareSimPlus_GhostMeasure.py) against measure_ref.py.

Synthetic frames (letterboxed, haze, a clipped light, a filled ghost, an
oval ghost with a rim, noise) are written as 8-bit PNGs and measured both
ways from the same pixels; the ghosts must also be found by find_ghosts and
linked across frames by match_frames, and an uncompressed float EXR must
read back exactly.  Needs numpy and PIL (for measure_ref), not Nuke.

    python3 tools/lens_match/tests/test_ghost_measure.py
"""

import array
import math
import os
import struct
import sys
import tempfile

import numpy as np
from PIL import Image as PILImage

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
sys.path.insert(0, os.path.join(HERE, '..', '..', '..', 'nuke'))
import measure_ref  # noqa: E402
import FlareSimPlus_GhostMeasure as gm  # noqa: E402

W, H = 960, 540
ACTIVE = [0, 70, 959, 469]        # 2.4:1 picture in a 16:9 frame


def make_frame(light, ghosts, seed, light_on=True):
    """Linear float image: haze + light + ghosts, then 8-bit sRGB PNG data."""
    rng = np.random.default_rng(seed)
    np.seterr(over='ignore')
    ys, xs = np.mgrid[0:H, 0:W].astype(np.float64)
    img = np.zeros((H, W, 3))
    img += 0.01 + 0.01 * xs[..., None] / W                    # room
    if light_on:
        lx, ly = light
        r2 = (xs - lx) ** 2 + (ys - ly) ** 2
        img += (0.25 * np.exp(-r2 / (2 * 60.0 ** 2)))[..., None] * np.array([1.0, 0.9, 0.8])
        img[r2 < 9 ** 2] = 1.2                                # clipped disc
        for kind, cx, cy, rx, ry, rgb in ghosts:
            q = ((xs - cx) / rx) ** 2 + ((ys - cy) / ry) ** 2
            if kind == 'blob':
                a = 0.12 / (1 + np.exp((q - 1.0) / 0.06))
            else:                                             # oval: dim inside, bright rim
                a = 0.03 / (1 + np.exp((q - 1.0) / 0.02)) + 0.10 * np.exp(-((np.sqrt(q) - 1.0) / 0.035) ** 2)
            img += a[..., None] * np.array(rgb)
    img += rng.normal(0, 0.002, img.shape)
    img[:ACTIVE[1]] = 0
    img[ACTIVE[3] + 1:] = 0
    disp = np.where(img <= 0.0031308, img * 12.92, 1.055 * np.clip(img, 0, None) ** (1 / 2.4) - 0.055)
    return (np.clip(disp, 0, 1) * 255 + 0.5).astype(np.uint8)


def to_gm(a):
    """measure_ref's linear float array -> GhostMeasure Image."""
    h, w = a.shape[:2]
    return gm.Image(w, h, *[array.array('f', a[..., c].astype(np.float32).ravel().tobytes()) for c in range(3)])


def write_exr(path, a, half=False):
    """Minimal uncompressed scanline EXR (B, G, R), for the reader test."""
    h, w = a.shape[:2]

    def attr(name, typ, data):
        return name.encode() + b'\0' + typ.encode() + b'\0' + struct.pack('<i', len(data)) + data
    ptype = 1 if half else 2
    ch = b''.join(c.encode() + b'\0' + struct.pack('<iB3xii', ptype, 0, 1, 1) for c in 'BGR') + b'\0'
    hdr = b'\x76\x2f\x31\x01' + struct.pack('<I', 2)
    hdr += attr('channels', 'chlist', ch) + attr('compression', 'compression', b'\0')
    hdr += attr('dataWindow', 'box2i', struct.pack('<4i', 0, 0, w - 1, h - 1))
    hdr += attr('displayWindow', 'box2i', struct.pack('<4i', 0, 0, w - 1, h - 1))
    hdr += attr('lineOrder', 'lineOrder', b'\0') + attr('pixelAspectRatio', 'float', struct.pack('<f', 1))
    hdr += attr('screenWindowCenter', 'v2f', struct.pack('<2f', 0, 0)) + attr('screenWindowWidth', 'float', struct.pack('<f', 1))
    hdr += b'\0'
    dt = '<f2' if half else '<f4'
    lines = []
    for y in range(h):
        body = b''.join(a[y, :, c].astype(dt).tobytes() for c in (2, 1, 0))
        lines.append(struct.pack('<ii', y, len(body)) + body)
    off = len(hdr) + 8 * h
    table = b''
    for l in lines:
        table += struct.pack('<Q', off)
        off += len(l)
    with open(path, 'wb') as f:
        f.write(hdr + table + b''.join(lines))


def main():
    tmp = tempfile.mkdtemp()
    fails = []

    def check(name, ok, detail=''):
        print('%-58s %s %s' % (name, 'ok' if ok else 'FAIL', detail))
        if not ok:
            fails.append(name)

    # Ghosts sit at m x the light's offset from the picture centre.
    pc = ((ACTIVE[0] + ACTIVE[2]) / 2.0, (ACTIVE[1] + ACTIVE[3]) / 2.0)
    lights = [(640, 200), (700, 330), (300, 180)]
    spec = {'image_dir': tmp, 'pattern': 'f_%04d.png', 'active': ACTIVE, 'frames': []}
    truth = []
    for i, L in enumerate(lights):
        off = (L[0] - pc[0], L[1] - pc[1])
        g = [('blob', pc[0] - 0.6 * off[0], pc[1] - 0.6 * off[1], 18, 14, (0.6, 0.8, 1.0)),
             ('oval', pc[0] - 1.3 * off[0], pc[1] - 1.3 * off[1], 70, 45, (1.0, 0.6, 0.9))]
        truth.append(g)
        on, offf = 10 + i, 100
        PILImage.fromarray(make_frame(L, g, i)).save(os.path.join(tmp, 'f_%04d.png' % on))
        if i == 0:
            PILImage.fromarray(make_frame(L, g, 99, light_on=False)).save(os.path.join(tmp, 'f_%04d.png' % offf))
        boxes = {'A': [g[0][1] - 40, g[0][2] - 35, g[0][1] + 40, g[0][2] + 35],
                 'B': [g[1][1] - 110, g[1][2] - 75, g[1][1] + 110, g[1][2] + 75]}
        spec['frames'].append({'on': on, 'off': offf, 'light': list(L), 'ghosts': boxes, 'shape': {'B': 'oval'}})

    ref = measure_ref.measure(spec)
    frames = []
    for fr, rec in zip(spec['frames'], ref):
        on = to_gm(measure_ref.load_lin(os.path.join(tmp, spec['pattern'] % fr['on'])))
        offi = to_gm(measure_ref.load_lin(os.path.join(tmp, spec['pattern'] % fr['off'])))
        d = on.minus(offi)
        lx, ly, n = gm.find_light(on, fr['light'])
        check('frame %d light' % fr['on'], abs(lx - rec['light_px'][0]) < 1e-3 and abs(ly - rec['light_px'][1]) < 1e-3
              and n == rec['light_sat_px'], '(%.2f, %.2f) vs (%.2f, %.2f)' % (lx, ly, *rec['light_px']))
        pa = gm.detect_picture_area(on)
        check('frame %d picture area' % fr['on'], pa == ACTIVE, '%s' % pa)
        L2 = gm.find_light(on, area=ACTIVE, off=offi)          # no hint
        check('frame %d light without a hint' % fr['on'], math.hypot(L2[0] - lx, L2[1] - ly) < 0.5)
        for gid, box in fr['ghosts'].items():
            shape = 'oval' if fr['shape'].get(gid) == 'oval' else 'auto'
            m = gm.measure_ghost(d, box, ACTIVE, shape)
            r = rec['ghosts'][gid]
            dp = math.hypot(m['pos'][0] - r['pos'][0], m['pos'][1] - r['pos'][1])
            ds = abs(m['size'] / r['size'] - 1)
            da = abs(m['aspect'] / r['aspect'] - 1)
            de = abs(m['energy'] / r['energy'] - 1)
            check('frame %d ghost %s (%s) matches measure_ref' % (fr['on'], gid, shape),
                  dp < 2e-4 and ds < 2e-3 and da < 2e-3 and de < 1e-3,
                  'pos %.1e size %.1e aspect %.1e energy %.1e' % (dp, ds, da, de))
        # detection
        cands = gm.find_ghosts(d, (lx, ly), ACTIVE)
        check('frame %d light glow not taken for a ghost' % fr['on'],
              not any(c['box'][0] <= lx <= c['box'][2] and c['box'][1] <= ly <= c['box'][3] for c in cands))
        frames.append({'light': gm.to_frame(ACTIVE, lx, ly), 'cands': cands})
        for gid, box in fr['ghosts'].items():
            cx, cy = (box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0
            hit = [c for c in cands if c['box'][0] <= cx <= c['box'][2] and c['box'][1] <= cy <= c['box'][3]]
            check('frame %d ghost %s found' % (fr['on'], gid), bool(hit), '%d candidates' % len(cands))
    tracks = gm.match_frames(frames)
    # each true ghost must be one track that has it in every frame
    for k, name in enumerate(('blob', 'oval')):
        ok = False
        for t in tracks:
            if len(t['members']) == len(frames) and all(
                    c['box'][0] <= truth[fi][k][1] <= c['box'][2] and c['box'][1] <= truth[fi][k][2] <= c['box'][3]
                    for fi, c in t['members'].items()):
                ok = True
        check('%s linked across all %d frames' % (name, len(frames)), ok,
              'tracks: %s' % ', '.join('%s:%d' % (t['label'], len(t['members'])) for t in tracks))

    # EXR reader
    a = measure_ref.load_lin(os.path.join(tmp, 'f_0010.png')).astype(np.float32) * 3.7
    for half in (False, True):
        p = os.path.join(tmp, 't.exr')
        write_exr(p, a, half)
        im = gm.read_exr(p)
        back = np.stack([np.frombuffer(c.tobytes(), np.float32).reshape(H, W) for c in (im.r, im.g, im.b)], -1)
        want = a.astype(np.float16).astype(np.float32) if half else a
        check('read_exr %s' % ('half' if half else 'float'), np.array_equal(back, want))

    # PNG writer round trip
    c = gm.Canvas(64, 32)
    c.ellipse(32, 16, 20, 10, (255, 200, 0))
    c.text(4, 4, 'AB', (0, 255, 255), 2)
    c.save(os.path.join(tmp, 'o.png'))
    back = np.asarray(PILImage.open(os.path.join(tmp, 'o.png')))
    check('write_png round trip', back.shape == (32, 64, 4) and
          np.array_equal(back.ravel(), np.frombuffer(bytes(c.buf), np.uint8)))

    print('%d failed' % len(fails) if fails else 'all passed')
    sys.exit(1 if fails else 0)


if __name__ == '__main__':
    main()

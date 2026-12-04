"""
ghost_check.py - the Lens Search node's light finding, letterbox, ghost
detection and measuring on the Hawk reference PNGs, without Nuke.

Runs with any Python that has PIL (Nuke 15's own python.exe does; no numpy
needed) and compares with the spec and measure_ref's measured JSON:

    python ghost_check.py REF_DIR VL55|APL50|VL35

Frames are decoded from sRGB like measure_ref.load_lin, so differences from
measure_ref here are the algorithm's, not Nuke's.
"""

import array
import json
import math
import os
import sys
import time

from PIL import Image as PILImage

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', '..', '..', 'nuke'))
import FlareSimPlus_GhostMeasure as gm  # noqa: E402

LUT = [(v / 255.0) / 12.92 if v / 255.0 <= 0.04045 else ((v / 255.0 + 0.055) / 1.055) ** 2.4 for v in range(256)]


def load(path):
    im = PILImage.open(path).convert('RGB')
    w, h = im.size
    r, g, b = im.split()
    ch = [array.array('f', (LUT[v] for v in c.tobytes())) for c in (r, g, b)]
    return gm.Image(w, h, *ch)


def main():
    ref_dir, case = sys.argv[1], sys.argv[2]
    spec_file, meas_file = {'VL55': ('spec_vl55.json', 'vl55_measured.json')}.get(
        case, ('spec_hawk.json', 'hawk_measured.json'))
    spec = json.load(open(os.path.join(HERE, spec_file)))
    meas = {m['on']: m for m in json.load(open(os.path.join(HERE, meas_file)))}
    info = spec['lenses'][case]
    fspec = {f['on']: f for f in spec['frames']}
    area = spec['active']
    W = area[2] - area[0] + 1
    frames_found = []
    for f in info['frames']:
        t0 = time.time()
        fs = fspec[f]
        on = load(os.path.join(ref_dir, spec['pattern'] % f))
        off = load(os.path.join(ref_dir, spec['pattern'] % fs['off'])) if fs.get('off') else None
        pa = gm.detect_picture_area(on)
        L = gm.find_light(on, area=area, off=off)
        Lh = gm.find_light(on, hint=fs['light'])
        ref = meas[f]
        print('frame %d: picture area %s (spec %s); light %s, with the spec hint %s, measure_ref %s  (%.4f of width off)'
              % (f, pa, area, [round(v, 1) for v in L[:2]], [round(v, 1) for v in Lh[:2]],
                 [round(v, 1) for v in ref['light_px']], math.hypot(L[0] - ref['light_px'][0], L[1] - ref['light_px'][1]) / W))
        diff = on.minus(off)
        for lab, box in fs['ghosts'].items():
            shape = 'oval' if fs.get('shape', {}).get(lab) == 'oval' else 'auto'
            m = gm.measure_ghost(diff, box, area, shape)
            r = ref['ghosts'].get(lab)
            if m is None or r is None:
                print('   ghost %s: measured %s, measure_ref %s' % (lab, m is not None, r is not None))
                continue
            print('   ghost %s (%s, measure_ref %s): pos diff %.4f width, size ratio %.3f, ours px %s ref px %s'
                  % (lab, m['method'], r.get('method'), math.hypot(m['pos'][0] - r['pos'][0], m['pos'][1] - r['pos'][1]),
                     m['size'] / r['size'] if r.get('size') else 0, [round(v) for v in m['px']],
                     [round(v) for v in r['px']]))
        cands = gm.find_ghosts(diff, L[:2], area)
        frames_found.append({'frame': f, 'light': gm.to_frame(area, L[0], L[1]), 'cands': cands, 'reliable': off is not None})
        for lab, box in fs['ghosts'].items():
            cx, cy = (box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0
            hit = [i for i, c in enumerate(cands) if c['box'][0] <= cx <= c['box'][2] and c['box'][1] <= cy <= c['box'][3]]
            print('   detect: spec ghost %s %s' % (lab, 'in candidate %s' % hit if hit else 'NOT FOUND'))
        for i, c in enumerate(cands):
            print('   candidate %d box %s energy %.3g' % (i, [int(v) for v in c['box']], c['energy']))
        print('   (%.1f s)' % (time.time() - t0))
    tracks = gm.match_frames(frames_found)
    if any(f['reliable'] for f in frames_found):
        gm.predict_missing(tracks, frames_found, area)
    for t in tracks:
        print('track %s: %s' % (t['label'], ', '.join('frame %d box %s%s' % (frames_found[fi]['frame'], [int(v) for v in c['box']],
                                                                               ' (predicted)' if c.get('predicted') else '')
                                                       for fi, c in sorted(t['members'].items()))))


if __name__ == '__main__':
    main()
